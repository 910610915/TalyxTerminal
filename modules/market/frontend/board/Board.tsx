/* The live Market panel: Markets (Global, A-shares [Overview/Sectors/Dragon-Tiger], US, HK, Crypto),
   Watchlists, Screener, Events, and Data (Library/Sources/Get data & recording). */
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import {
  requestPanelBack, ModuleContextProvider, TxButton, TxIcon, TxIconButton, TxSearch, TxSegmented, TxTabs, useTxToast, type Json,
} from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, panelCall, type StartupLaunchFailure } from "../panel/data";
import { marketPanelStyles } from "../panel/styles";
import { routeToBoardPlace, type MarketRoute } from "../panel/targets";
import { hasBrokenEnabledSource, type SourceHealthRow } from "./sourceHealth";
import { boardStyles } from "./styles";
import { usePageBack } from "../usePageBack";
import { CnLhb } from "./CnLhb";
import { CnSectors } from "./CnSectors";
import { CryptoPage, type CryptoStart } from "./CryptoPage";
import { BoardDetailModeContext, BoardDownloadContext, type DownloadSymbolTarget } from "./Detail";
import { Events } from "./Events";
import { GlobalPage, type GlobalEditHandle } from "./GlobalPage";
import { HkPage } from "./HkPage";
import { SymbolPicker } from "./LeftColumn";
import { LiveDataPanel } from "./LiveDataPanel";
import type {
  Area, CnPage, DataView, EventsKindFilter, EventsMarketFilter, GetTab, Keys, MarketTab, Place, ScreenList, ScreenMode,
} from "./nav";
import { Overview, type OverviewStart } from "./Overview";
import { Screener } from "./Screener";
import { TwPage } from "./TwPage";
import { UsPage } from "./UsPage";
import { Watchlists } from "./Watchlists";

export interface BoardStart extends OverviewStart, CryptoStart {
  area?: Area;
  market?: MarketTab;
  page?: CnPage;
  list?: ScreenList;
  mode?: ScreenMode;
  data?: DataView;
  getTab?: GetTab;
  search?: string;
  watchlistId?: string;
  screenId?: string;
  sourceId?: string;
  eventsKind?: EventsKindFilter;
  eventsMarket?: EventsMarketFilter;
}

export function boardStart(state: Json): BoardStart {
  if (!state || typeof state !== "object" || Array.isArray(state)) return {};
  const s = state as Record<string, Json>;
  const text = (k: string) => (typeof s[k] === "string" ? (s[k] as string) : undefined);
  const one = <T extends string>(k: string, values: readonly T[]) => values.find(v => v === s[k]);
  return {
    area: one("area", ["markets", "watchlists", "screener", "events", "data"] as const),
    market: one("market", ["global", "a-shares", "us", "hk", "tw", "crypto"] as const),
    page: one("page", ["overview", "sectors", "dragon-tiger"] as const),
    list: one("list", ["mine", "limit", "yest", "margin"] as const),
    mode: one("mode", ["conditions", "formula", "script"] as const),
    data: one("data", ["library", "sources", "get"] as const),
    getTab: one("getTab", ["history", "live"] as const),
    scope: one("scope", ["spot", "perp", "perp:all"] as const),
    mapSize: one("mapSize", ["oi", "turnover", "cap"] as const),
    pick: text("pick"),
    search: text("search"),
    watchlistId: text("watchlistId"),
    screenId: text("screenId"),
    sourceId: text("sourceId"),
    eventsKind: one("eventsKind", ["all", "D", "C", "E"] as const),
    eventsMarket: one("eventsMarket", ["all", "CN", "US", "HK", "CR"] as const),
  };
}

function LiveFound({ query, onPick }: { query: string; onPick: () => void }) {
  const ctx = useContext(ModuleContextProvider)!;
  const [active, setActive] = useState(0);
  const [rows, setRows] = useState<Instrument[]>([]);
  const reqId = useRef(0);

  useEffect(() => {
    const q = query.trim();
    if (!q) { setRows([]); return; }
    const seq = ++reqId.current;
    const timer = window.setTimeout(() => {
      void createClient(ctx)["instruments.search"]({ query: q, limit: 14 }).then(page => {
        if (reqId.current === seq) {
          setRows(page.results.map(r => r.instrument as Instrument));
          setActive(0);
        }
      }).catch(() => { if (reqId.current === seq) setRows([]); });
    }, 100);
    return () => { window.clearTimeout(timer); };
  }, [ctx, query]);

  if (!rows.length) return null;

  const openChart = (inst: Instrument) => {
    void ctx.platform.panels.openTarget({ module: "chart", panelType: "main", objectId: `instrument:${inst.instrumentId}` });
    onPick();
  };

  const whereLabel = (inst: Instrument) => {
    if (inst.venueId.startsWith("mt5:")) return `${inst.venueId.slice(4)} · MT5`;
    return inst.venueId;
  };

  return <div className="tx-menu tx-glass mkb-found" role="listbox" aria-label={t("Search instruments")}>
    {rows.map((inst, i) => <div key={inst.instrumentId} className="tx-menu-item" role="option" aria-selected={i === active}
      data-highlighted={i === active ? "" : undefined} onMouseEnter={() => setActive(i)} onClick={() => openChart(inst)}>
      <span className="tx-menu-text">
        <b>{inst.name || inst.displaySymbol || inst.symbol}</b>
        <span className="mkb-num">{inst.displaySymbol || inst.symbol}</span>
      </span>
      <span className="w">{whereLabel(inst)}</span>
      {i === active && <span className="acts" onClick={e => e.stopPropagation()}>
        <TxIconButton size="sm" icon="line-chart" label={t("Chart")} onClick={() => openChart(inst)} />
      </span>}
    </div>)}
  </div>;
}

export function Board({ start, initialRoute = null, registerRoute, onStateChange, onScreenerDirtyChange }: {
  start: BoardStart;
  initialRoute?: MarketRoute | null;
  registerRoute?: (handler: (route: MarketRoute) => void) => void;
  onStateChange?: (state: Json, notify: boolean) => void;
  onScreenerDirtyChange?: (dirty: boolean) => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const root = useRef<HTMLDivElement>(null);
  const keys: Keys = useRef(null);
  const [width, setWidth] = useState(0);
  const mappedInitial = initialRoute ? routeToBoardPlace(initialRoute) : null;
  const [place, setPlace] = useState<Place>({
    area: mappedInitial?.area ?? start.area ?? "markets",
    market: start.market ?? "a-shares",
    page: start.page ?? "overview",
    list: start.list ?? "mine",
    mode: initialRoute?.screenMode ?? start.mode ?? "conditions",
    data: mappedInitial?.data ?? start.data ?? "library",
    getTab: mappedInitial?.getTab ?? start.getTab ?? "history",
    eventsKind: start.eventsKind ?? "all",
    eventsMarket: start.eventsMarket ?? "all",
  });
  const [selectedWatchlistId, setSelectedWatchlistId] = useState<string | null>(initialRoute?.watchlistId ?? start.watchlistId ?? null);
  const [selectedScreenId, setSelectedScreenId] = useState<string | null>(initialRoute?.screenId ?? start.screenId ?? null);
  const [screenRefreshSeq, setScreenRefreshSeq] = useState(0);
  const [selectedSourceId, setSelectedSourceId] = useState<string | null>(initialRoute?.sourceId ?? start.sourceId ?? null);
  const [sourceFailed, setSourceFailed] = useState(false);
  const [opening, setOpening] = useState(true);
  const [query, setQuery] = useState(start.search ?? "");
  const [found, setFound] = useState(!!start.search);
  const [editingGlobal, setEditingGlobal] = useState(false);
  const [savingGlobal, setSavingGlobal] = useState(false);
  const [globalSaveErr, setGlobalSaveErr] = useState<string | null>(null);
  const [downloadTarget, setDownloadTarget] = useState<DownloadSymbolTarget | null>(null);
  const [detailMode, setDetailMode] = useState<"1D" | "D">("1D");
  const detailModeValue = useMemo(() => ({ mode: detailMode, setMode: setDetailMode }), [detailMode]);
  const globalEditRef = useRef<GlobalEditHandle | null>(null);
  const stateMounted = useRef(false);

  useEffect(() => {
    if (!onStateChange) return;
    const next: Record<string, Json> = {
      area: place.area,
      market: place.market,
      page: place.page,
      list: place.list,
      mode: place.mode,
      data: place.data,
      ...(place.getTab ? { getTab: place.getTab } : {}),
    };
    if (selectedWatchlistId) next.watchlistId = selectedWatchlistId;
    if (selectedScreenId) next.screenId = selectedScreenId;
    if (selectedSourceId) next.sourceId = selectedSourceId;
    onStateChange(next, stateMounted.current);
    stateMounted.current = true;
  }, [onStateChange, place, selectedWatchlistId, selectedScreenId, selectedSourceId]);

  const go = (to: Partial<Place>) => {
    setSelectedScreenId(null);
    setPlace(p => ({
      ...p,
      ...to,
      eventsKind: to.eventsKind ?? (to.area === "events" ? "all" : p.eventsKind),
      eventsMarket: to.eventsMarket ?? (to.area === "events" ? "all" : p.eventsMarket),
    }));
    setOpening(false);
    setEditingGlobal(false);
    setGlobalSaveErr(null);
  };

  const openSelectedScreen = (id: string) => {
    go({ area: "screener" });
    setSelectedScreenId(id);
  };

  const pageKey = place.area === "markets" ? [place.area, place.market, place.market === "a-shares" ? place.page : ""]
    : place.area === "data" ? [place.area, place.data] : place.area === "screener" ? [place.area, place.list, place.mode, selectedScreenId] : [place.area];
  const goBack = usePageBack(ctx, JSON.stringify(pageKey), {place, selectedWatchlistId, selectedScreenId, selectedSourceId},
    previous => {
      setPlace(previous.place);
      setSelectedWatchlistId(previous.selectedWatchlistId);
      setSelectedScreenId(previous.selectedScreenId);
      setSelectedSourceId(previous.selectedSourceId);
      setOpening(false);
      setFound(false);
    }, () => {
      if (place.area === "markets") {
        if (place.market === "a-shares" && place.page !== "overview") { go({page:"overview"}); return true; }
        return false;
      }
      go({area: "markets"});
      return true;
    });

  const goRef = useRef(go);
  goRef.current = go;
  const openDownloadFor = useCallback((target: DownloadSymbolTarget) => {
    setDownloadTarget(target);
    goRef.current({ area: "data", data: "get" });
  }, []);
  const clearDownloadTarget = useCallback(() => {
    setDownloadTarget(null);
  }, []);

  useEffect(() => {
    if (!registerRoute) return;
    registerRoute(route => {
      const next = routeToBoardPlace(route);
      if (route.watchlistId !== undefined) setSelectedWatchlistId(route.watchlistId ?? null);
      if (route.screenId !== undefined) {
        setSelectedScreenId(route.screenId ?? null);
        setScreenRefreshSeq(seq => seq + 1);
      }
      if (route.sourceId !== undefined) setSelectedSourceId(route.sourceId ?? null);
      setPlace(p => ({
        ...p,
        area: next.area,
        data: next.data ?? p.data,
        ...(next.getTab ? { getTab: next.getTab } : {}),
        ...(route.screenMode ? { mode: route.screenMode } : {}),
      }));
      setOpening(false);
    });
  }, [registerRoute]);

  const showToast = useTxToast();
  const shownLaunchFailureRef = useRef<string | null>(null);
  const currentLocationRef = useRef({ area: place.area, data: place.data, sourceId: selectedSourceId });
  currentLocationRef.current = { area: place.area, data: place.data, sourceId: selectedSourceId };

  useEffect(() => {
    let alive = true;
    void panelCall<{ sources: SourceHealthRow[]; startupLaunchFailure?: StartupLaunchFailure | null }>(ctx, "sources")
      .then(res => {
        if (!alive) return;
        setSourceFailed(hasBrokenEnabledSource(res.sources ?? []));
        const failure = res.startupLaunchFailure;
        if (failure && failure.id && shownLaunchFailureRef.current !== failure.id) {
          shownLaunchFailureRef.current = failure.id;
          void panelCall(ctx, "ack_startup_launch_failure", { id: failure.id }).catch(() => undefined);
          const loc = currentLocationRef.current;
          // If the user already arrived directly at this source's settings (e.g., via platform notification banner), acknowledge quietly.
          if (loc.area === "data" && loc.data === "sources" && loc.sourceId === failure.source) return;
          showToast({
            id: failure.id,
            tone: "failed",
            duration: 10000,
            title: t("Could not start {source}", { source: t(failure.sourceName) }),
            detail: failure.message,
            action: {
              label: t("Open settings"),
              onClick: () => {
                setSelectedSourceId(failure.source);
                goRef.current({ area: "data", data: "sources" });
              },
            },
          });
        }
      }).catch(() => undefined);
    return () => { alive = false; };
  }, [ctx, showToast]);

  useLayoutEffect(() => {
    const element = root.current!;
    const measure = () => {
      const next = element.clientWidth;
      if (next > 0) setWidth(next);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const element = root.current!, focused = element.ownerDocument.activeElement;
    if (!focused || focused === element.ownerDocument.body) element.focus({ preventScroll: true });
  }, [place.area]);

  useEffect(() => {
    const close = (event: PointerEvent) => { if (!(event.target as Element).closest?.(".mkb-find")) setFound(false); };
    const element = root.current!;
    element.addEventListener("pointerdown", close);
    return () => element.removeEventListener("pointerdown", close);
  }, []);

  const saveGlobalEdit = async () => {
    if (!globalEditRef.current) return;
    setSavingGlobal(true);
    setGlobalSaveErr(null);
    try {
      await globalEditRef.current.save();
      setEditingGlobal(false);
    } catch (err) {
      setGlobalSaveErr(errorText(err));
    } finally {
      setSavingGlobal(false);
    }
  };

  const cancelGlobalEdit = () => {
    globalEditRef.current?.cancel();
    setEditingGlobal(false);
    setGlobalSaveErr(null);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement | null;
    const typing = Boolean(target && (/INPUT|TEXTAREA|SELECT/.test(target.tagName) || target.isContentEditable));
    if (typing) { if (event.key === "Escape") { setQuery(""); setFound(false); } return; }
    if (event.key === "/" && place.area !== "data") { event.preventDefault(); root.current?.querySelector<HTMLInputElement>(".mkb-find input")?.focus(); return; }
    if (target?.closest("button, [role=button], [role=tab]") && (event.key === " " || event.key === "Enter")) return;
    if (keys.current?.(event)) event.preventDefault();
  };

  const { area, market, page } = place;
  const markets = [
    { value: "global" as const, label: t("Global") },
    { value: "a-shares" as const, label: t("A-shares") },
    { value: "us" as const, label: t("US") },
    { value: "hk" as const, label: t("HK") },
    { value: "tw" as const, label: t("Taiwan") },
    { value: "crypto" as const, label: t.c("market", "Crypto") },
  ];
  const pages = [
    { value: "overview" as const, label: t("Overview") },
    { value: "sectors" as const, label: t("Sectors") },
    { value: "dragon-tiger" as const, label: t("Dragon-Tiger") },
  ];
  const begin: BoardStart = opening ? start : {};
  const at = `${area}/${market}/${page}/${place.list}/${place.mode}`;

  let content = null;
  if (width > 0) {
    if (area === "watchlists") content = <Watchlists width={width} keys={keys} selectedId={selectedWatchlistId} onSelectList={setSelectedWatchlistId} />;
    else if (area === "screener") content = <Screener key={`${place.list}/${place.mode}`} list={place.list} mode={place.mode} keys={keys} selectedId={selectedScreenId} refreshSeq={screenRefreshSeq} onDirtyChange={onScreenerDirtyChange} />;
    else if (area === "events") content = <Events keys={keys} initialKind={place.eventsKind} initialMarket={place.eventsMarket} />;
    else if (market === "global") content = <GlobalPage width={width} keys={keys} editing={editingGlobal} editRef={globalEditRef} onCancelEdit={() => setEditingGlobal(false)} />;
    else if (market === "us") content = <UsPage keys={keys} go={go} start={begin} onSelectScreen={openSelectedScreen} onSelectWatchlist={id => { setSelectedWatchlistId(id); go({ area: "watchlists" }); }} />;
    else if (market === "hk") content = <HkPage keys={keys} go={go} onSelectScreen={openSelectedScreen} onSelectWatchlist={id => { setSelectedWatchlistId(id); go({ area: "watchlists" }); }} />;
    else if (market === "tw") content = <TwPage keys={keys} go={go} onSelectScreen={openSelectedScreen} onSelectWatchlist={id => { setSelectedWatchlistId(id); go({ area: "watchlists" }); }} />;
    else if (market === "crypto") content = <CryptoPage keys={keys} go={go} start={begin} onSelectScreen={openSelectedScreen} onSelectWatchlist={id => { setSelectedWatchlistId(id); go({ area: "watchlists" }); }} />;
    else if (page === "sectors") content = <CnSectors keys={keys} go={go} />;
    else if (page === "dragon-tiger") content = <CnLhb keys={keys} />;
    else content = <Overview start={begin} keys={keys} go={go} onSelectScreen={openSelectedScreen} onSelectWatchlist={id => { setSelectedWatchlistId(id); go({ area: "watchlists" }); }} />;
  }

  const shown = useRef("");
  if (shown.current !== `${at}/${place.data}`) { shown.current = `${at}/${place.data}`; keys.current = null; }

  return <BoardDownloadContext.Provider value={openDownloadFor}>
    <BoardDetailModeContext.Provider value={detailModeValue}>
    <div className="mkb" ref={root} tabIndex={-1} onKeyDown={onKeyDown} data-tx-density="standard" data-narrow={width > 0 && width <= 1149 ? "" : undefined}>
      <style>{boardStyles + "\n" + marketPanelStyles}</style>
      {area === "data" ? (
        <LiveDataPanel view={place.data} getTab={place.getTab} go={go} keys={keys} initialSourceId={selectedSourceId}
          initialDownloadSymbol={downloadTarget} onConsumeInitialDownloadSymbol={clearDownloadTarget}
          onBack={goBack} onFailedChange={setSourceFailed} />
      ) : <>
        <header className="mkb-top">
          {(area !== "markets" || (market === "a-shares" && page !== "overview")) &&
            <TxIconButton size="sm" icon="arrow-left" label={t("Back")}
              onClick={() => requestPanelBack(ctx)} />}
          <div className="mkb-areas"><TxTabs value={area} onChange={next => go({ area: next })} options={[
            { value: "markets", label: t("Markets") },
            { value: "watchlists", label: t("Watchlists") },
            { value: "screener", label: t("Screener") },
            { value: "events", label: t("Events") },
          ]} /></div>
          <div className="mkb-top-end">
            <div className="mkb-find">
              <TxSearch value={query} placeholder={t("Search instruments")} onValueChange={value => { setQuery(value); setFound(!!value); }} onFocus={() => setFound(!!query)} />
              {!query && <kbd className="tx-kbd">/</kbd>}
              {query && found && <LiveFound query={query} onPick={() => { setFound(false); setQuery(""); }} />}
            </div>
            <TxButton variant="quiet" size="sm" className="mkb-data" data-fix={sourceFailed ? "" : undefined} onClick={() => go({ area: "data", data: sourceFailed ? "sources" : "library" })}>
              <TxIcon name="layers" /><span>{t("Data")}</span>{sourceFailed && <i className="mkb-mark" />}
            </TxButton>
          </div>
        </header>
        {area === "markets" && <div className="mkb-sub">
          <TxSegmented value={market} onChange={next => go({ market: next })} options={markets} />
          {market === "a-shares" && <><span className="mkb-vsep" /><TxSegmented variant="tool" value={page} onChange={next => go({ page: next })} options={pages} /></>}
          {market === "global" && <div className="mkb-end">
            {editingGlobal ? <>
              <SymbolPicker align="right" placeholder={t("Add symbol…")}
                onSelect={inst => globalEditRef.current?.add(inst)}
                onEscape={cancelGlobalEdit} />
              <TxButton size="sm" variant="primary" disabled={savingGlobal} onClick={() => void saveGlobalEdit()}><span>{t("Save")}</span></TxButton>
              <TxButton size="sm" variant="quiet" disabled={savingGlobal} onClick={cancelGlobalEdit}><span>{t("Cancel")}</span></TxButton>
            </> : <TxButton size="sm" variant="quiet" onClick={() => { setGlobalSaveErr(null); globalEditRef.current?.start(); setEditingGlobal(true); }}><span>{t("Edit")}</span></TxButton>}
          </div>}
        </div>}
        {globalSaveErr && area === "markets" && market === "global" && (
          <div className="mkb-err-bar">
            <span title={globalSaveErr}>{globalSaveErr}</span>
            <TxButton size="sm" variant="quiet" onClick={() => setGlobalSaveErr(null)}><span>{t.c("action", "Close")}</span></TxButton>
          </div>
        )}
        {content ?? <div className="mkb-blank" />}
      </>}
    </div>
    </BoardDetailModeContext.Provider>
  </BoardDownloadContext.Provider>;
}
