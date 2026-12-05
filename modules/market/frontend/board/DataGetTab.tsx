/* Market Data panel · Get data tab: Download history (with priceBasis, race-safe estimate_fetch) & Live recording shell. */
import { Fragment, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxCheckbox, TxEmpty, TxIcon, TxIconButton,
  TxInput, TxProgress, TxSearch, TxSegmented,
} from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import {
  errorText, formatBytes, listOf, marketCall, panelCall, tasksOf,
  type FetchInput, type JobRow,
} from "../panel/data";
import {
  applyPriceBasisToKinds, capabilitiesFor, capabilitiesForSymbol, dateDaysAgo, dateYearsAgo,
  formatDuration, instrumentToSymbol, mergeCapabilities, supportsPriceBasis, symbolVenueBadge,
  VENUE_LABELS,
  type GetListsPayload, type GetMode, type InitialDownloadSymbol, type LiveSourceRow,
  type MarketCapabilities, type PickedList, type PriceBasisOption, type RecordingRow, type TargetTab,
} from "./dataPanelShared";
import { num } from "./format";
import { LiveRecordingTab } from "./LiveRecordingTab";
import { isEnabledSourceBroken, sourceErrorHint } from "./sourceHealth";

export function DataGetTab({
  recordings, sources, jobs, initialDownloadSymbol, onConsumeInitialDownloadSymbol, onViewLibrary, onRefresh,
}: {
  recordings: RecordingRow[];
  sources: LiveSourceRow[];
  jobs: JobRow[];
  initialDownloadSymbol?: InitialDownloadSymbol | null;
  onConsumeInitialDownloadSymbol?: () => void;
  onViewLibrary: () => void;
  onRefresh: () => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [mode, setMode] = useState<GetMode>("history");
  const [targetTab, setTargetTab] = useState<TargetTab>("lists");
  const [lists, setLists] = useState<GetListsPayload | null>(null);
  const [listsLoading, setListsLoading] = useState(true);
  const [listsError, setListsError] = useState<string | null>(null);

  // Download History: Symbols mode state
  const [symQuery, setSymQuery] = useState("");
  const [symHits, setSymHits] = useState<InitialDownloadSymbol[]>([]);
  const [pickedSymbols, setPickedSymbols] = useState<InitialDownloadSymbol[]>([]);

  // Download History: Lists mode & configuration state
  const [pickedList, setPickedList] = useState<PickedList | null>(null);
  const [selectedKinds, setSelectedKinds] = useState<Record<string, boolean>>({});
  const [priceBasis, setPriceBasis] = useState<PriceBasisOption>("last");
  const [includeDelisted, setIncludeDelisted] = useState(false);
  const [startDate, setStartDate] = useState(() => dateYearsAgo(5));
  const [endDate, setEndDate] = useState("");
  const [disk, setDisk] = useState<{ drive: string; free: number } | null>(null);
  const [estimate, setEstimate] = useState<ContractTypes["estimate_fetch"]["output"] | null>(null);
  const [estimateError, setEstimateError] = useState<string | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [screenTargets, setScreenTargets] = useState<{ screenId: string; symbols: string[]; count: number } | null>(null);
  const [resolvingScreen, setResolvingScreen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [retryingSources, setRetryingSources] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [downloadSubmitted, setDownloadSubmitted] = useState(false);
  const knownDoneJobsRef = useRef<Set<string>>(new Set());
  const estReqIdRef = useRef(0);
  const symReqIdRef = useRef(0);

  const loadLists = useCallback(() => {
    let alive = true;
    setListsLoading(true);
    setListsError(null);
    void panelCall<GetListsPayload>(ctx, "get_lists").then(data => {
      if (!alive) return;
      setLists(data);
      setListsLoading(false);
    }).catch(err => {
      if (!alive) return;
      setListsError(errorText(err));
      setListsLoading(false);
    });
    void panelCall<{ drive: string; free: number }>(ctx, "disk").then(d => { if (alive) setDisk(d); }).catch(() => undefined);
    return () => { alive = false; };
  }, [ctx]);

  useEffect(() => loadLists(), [loadLists]);

  useEffect(() => {
    if (!initialDownloadSymbol) return;
    setMode("history");
    setTargetTab("symbols");
    setPickedSymbols(prev => (
      prev.some(s => s.instrumentId === initialDownloadSymbol.instrumentId)
        ? prev
        : [...prev, initialDownloadSymbol]
    ));
    setProblem(null);
    onConsumeInitialDownloadSymbol?.();
  }, [initialDownloadSymbol, onConsumeInitialDownloadSymbol]);

  useEffect(() => {
    const q = symQuery.trim();
    if (!q) {
      symReqIdRef.current += 1;
      setSymHits([]);
      return;
    }
    const seq = ++symReqIdRef.current;
    const timer = window.setTimeout(() => {
      void createClient(ctx)["instruments.search"]({ query: q, limit: 20 }).then(page => {
        if (symReqIdRef.current !== seq) return;
        setSymHits(page.results.map(r => instrumentToSymbol(r.instrument as Instrument)));
      }).catch(err => {
        if (symReqIdRef.current === seq) {
          setSymHits([]);
          setProblem(errorText(err));
        }
      });
    }, 150);
    return () => { window.clearTimeout(timer); };
  }, [ctx, symQuery]);

  const allGroups = useMemo(() => {
    const wlItems: PickedList[] = (lists?.watchlists ?? [])
      .filter(w => w.count > 0)
      .map(w => ({
        key: `wl:${w.id}`, label: w.name, count: w.count, market: w.market, kind: "watchlist",
        id: w.id, symbols: w.symbols, venue: w.venue, marketType: w.marketType,
      }));
    const screenItems: PickedList[] = (lists?.screens ?? []).map(sc => ({
      key: `screen:${sc.id}`, label: sc.name, count: null, market: sc.market, kind: "screen",
      id: sc.id, targetMarket: sc.targetMarket ?? null, symbols: sc.symbols ?? undefined,
    }));
    const idxItems: PickedList[] = (lists?.indices ?? [])
      .filter(i => i.count > 0)
      .map(i => ({
        key: `index:${i.id}`, label: i.name, count: i.count, market: i.market, kind: "index",
        id: i.id, indexSymbol: i.symbol,
      }));
    const rawEquity = lists?.equityMarkets ?? (lists?.markets ?? []).filter(m => m.market !== "crypto");
    const rawCrypto = lists?.cryptoMarkets ?? (lists?.markets ?? []).filter(m => m.market === "crypto");
    const equityItems: PickedList[] = rawEquity
      .filter(m => m.count > 0)
      .map(m => ({
        key: `mkt:${m.id}`, label: m.name, count: m.count, market: m.market, kind: "market",
        id: m.id, supportsDelisted: m.supportsDelisted, venue: m.venue, marketType: m.marketType,
      }));
    const cryptoItems: PickedList[] = rawCrypto
      .filter(m => m.count > 0)
      .map(m => ({
        key: `mkt:${m.id}`, label: m.name, count: m.count, market: m.market, kind: "market",
        id: m.id, supportsDelisted: m.supportsDelisted, venue: m.venue, marketType: m.marketType,
      }));
    return { wlItems, screenItems, idxItems, equityItems, cryptoItems };
  }, [lists]);

  const failedCryptoSources = useMemo(
    () => sources.filter(s => s.source.sourceId in VENUE_LABELS && isEnabledSourceBroken(s)),
    [sources],
  );

  useEffect(() => {
    if (!lists || pickedList) return;
    const candidates = [
      ...allGroups.idxItems,
      ...allGroups.equityItems,
      ...allGroups.cryptoItems,
      ...allGroups.wlItems,
      ...allGroups.screenItems,
    ];
    setPickedList(candidates[0] ?? null);
  }, [lists, pickedList, allGroups]);

  const activeHistoryCaps = useMemo<MarketCapabilities>(() => {
    if (targetTab === "symbols") {
      if (pickedSymbols.length === 0) return { downloadKinds: [], recordKinds: [] };
      return mergeCapabilities(pickedSymbols.map(s => capabilitiesForSymbol(lists, s)));
    }
    return capabilitiesFor(lists, pickedList);
  }, [lists, targetTab, pickedSymbols, pickedList]);

  const offeredDownload = activeHistoryCaps.downloadKinds;
  const targetSig = targetTab === "symbols"
    ? `sym:${pickedSymbols.map(s => s.instrumentId).join(",")}`
    : `list:${pickedList?.key ?? ""}`;
  const showPriceBasis = useMemo(
    () => supportsPriceBasis(targetTab, pickedSymbols, pickedList),
    [targetTab, pickedSymbols, pickedList],
  );

  useEffect(() => {
    const validDl = new Set(offeredDownload.map(k => k.id));
    setSelectedKinds(prev => {
      const next: Record<string, boolean> = {};
      for (const [k, v] of Object.entries(prev)) {
        if (v && validDl.has(k)) next[k] = true;
      }
      if (Object.keys(next).length === 0 && offeredDownload.length > 0) {
        next[offeredDownload[0]!.id] = true;
      }
      return next;
    });
    if (targetTab !== "lists" || !pickedList?.supportsDelisted) setIncludeDelisted(false);
    if (!showPriceBasis) setPriceBasis("last");
  }, [targetSig, targetTab, pickedList?.supportsDelisted, offeredDownload, showPriceBasis]);

  const chosenDownload = useMemo(
    () => offeredDownload.filter(k => selectedKinds[k.id]),
    [offeredDownload, selectedKinds],
  );
  const chosenDownloadKey = chosenDownload.map(k => k.id).join(",");

  useEffect(() => {
    if (targetTab !== "lists" || pickedList?.kind !== "screen") {
      setScreenTargets(null);
      setResolvingScreen(false);
      return;
    }
    let alive = true;
    setResolvingScreen(true);
    setScreenTargets(null);
    setProblem(null);
    void panelCall<{ screenId: string; symbols: string[]; count: number }>(ctx, "resolve_screen_targets", { screenId: pickedList.id })
      .then(res => {
        if (!alive) return;
        setScreenTargets(res);
        setResolvingScreen(false);
      })
      .catch(err => {
        if (!alive) return;
        setScreenTargets({ screenId: pickedList.id, symbols: [], count: 0 });
        setProblem(errorText(err));
        setResolvingScreen(false);
      });
    return () => { alive = false; };
  }, [ctx, targetTab, pickedList?.kind, pickedList?.id]);

  const resolvedScreenSymbols = targetTab === "lists" && pickedList?.kind === "screen" && screenTargets?.screenId === pickedList.id
    ? screenTargets.symbols : null;
  const effectiveCount = targetTab === "symbols"
    ? pickedSymbols.length
    : pickedList?.kind === "screen"
      ? (resolvedScreenSymbols ? resolvedScreenSymbols.length : null)
      : (pickedList?.count ?? null);
  const screenEmpty = targetTab === "lists" && pickedList?.kind === "screen"
    && !resolvingScreen && resolvedScreenSymbols !== null && resolvedScreenSymbols.length === 0;

  const targetSummaryLabel = useMemo(() => {
    if (targetTab === "symbols") {
      if (pickedSymbols.length === 0) return "—";
      if (pickedSymbols.length === 1) return pickedSymbols[0]!.label;
      return t("{first} +{rest} symbols", { first: pickedSymbols[0]!.symbol, rest: pickedSymbols.length - 1 });
    }
    if (!pickedList) return "—";
    if (resolvingScreen) return `${pickedList.label} · ${t("Loading…")}`;
    return effectiveCount != null ? `${pickedList.label} · ${num(effectiveCount, 0)}` : pickedList.label;
  }, [targetTab, pickedSymbols, pickedList, resolvingScreen, effectiveCount]);

  // Live backend estimate via market.estimate_fetch with strict reqId guard and visible error reporting.
  useEffect(() => {
    if (mode !== "history" || chosenDownload.length === 0) {
      estReqIdRef.current += 1;
      setEstimate(null);
      setEstimateError(null);
      setEstimating(false);
      return;
    }
    if (targetTab === "symbols" && pickedSymbols.length === 0) {
      estReqIdRef.current += 1;
      setEstimate(null);
      setEstimateError(null);
      setEstimating(false);
      return;
    }
    if (targetTab === "lists") {
      if (!pickedList) {
        estReqIdRef.current += 1;
        setEstimate(null);
        setEstimateError(null);
        setEstimating(false);
        return;
      }
      if (pickedList.kind === "screen" && (resolvingScreen || !resolvedScreenSymbols || resolvedScreenSymbols.length === 0)) {
        estReqIdRef.current += 1;
        setEstimate(null);
        setEstimateError(null);
        setEstimating(false);
        return;
      }
    }
    const seq = ++estReqIdRef.current;
    setEstimating(true);
    setEstimateError(null);
    const timer = window.setTimeout(() => {
      try {
        const rawKinds = applyPriceBasisToKinds(chosenDownload.map(k => k.fetchKind), priceBasis, showPriceBasis);
        const data = listOf<NonNullable<FetchInput["data"]>>(rawKinds, 1, 20);
        const req: Record<string, unknown> = { data, start: startDate || null, end: endDate || null };
        if (targetTab === "symbols") {
          req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(pickedSymbols.map(s => s.instrumentId), 1, 10000);
        } else if (pickedList?.kind === "index" && pickedList.indexSymbol) {
          req.index = { symbol: pickedList.indexSymbol };
        } else if (pickedList?.kind === "market") {
          req.market = pickedList.id;
          if (includeDelisted && pickedList.supportsDelisted) req.includeInactive = true;
        } else if (pickedList?.kind === "screen" && resolvedScreenSymbols && resolvedScreenSymbols.length) {
          req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(resolvedScreenSymbols, 1, 10000);
        } else if (pickedList?.symbols && pickedList.symbols.length) {
          req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(pickedList.symbols, 1, 10000);
        } else {
          if (estReqIdRef.current === seq) setEstimating(false);
          return;
        }
        void createClient(ctx).estimate_fetch(req as ContractTypes["estimate_fetch"]["input"]).then(res => {
          if (estReqIdRef.current !== seq) return;
          setEstimate(res);
          setEstimateError(null);
          setEstimating(false);
        }).catch(err => {
          if (estReqIdRef.current !== seq) return;
          setEstimate(null);
          setEstimateError(errorText(err));
          setEstimating(false);
        });
      } catch (err) {
        if (estReqIdRef.current === seq) {
          setEstimate(null);
          setEstimateError(errorText(err));
          setEstimating(false);
        }
      }
    }, 220);
    return () => { window.clearTimeout(timer); };
  }, [ctx, mode, targetTab, pickedSymbols, pickedList, chosenDownloadKey, priceBasis, showPriceBasis, startDate, endDate, includeDelisted, resolvingScreen, resolvedScreenSymbols]);

  const estimateWarnings = estimate?.failures ?? [];

  const hasValidHistoryTarget = targetTab === "symbols"
    ? pickedSymbols.length > 0
    : pickedList?.kind === "screen"
      ? (!resolvingScreen && Boolean(resolvedScreenSymbols && resolvedScreenSymbols.length > 0))
      : Boolean(pickedList);
  const canStartHistory = hasValidHistoryTarget && chosenDownload.length > 0 && !busy;

  const toggleDownloadKind = (kindId: string, next: boolean) => {
    setSelectedKinds(prev => ({ ...prev, [kindId]: next }));
    if (kindId === "trades" && next) {
      const thirtyDaysAgo = dateDaysAgo(30);
      if (!startDate || startDate < thirtyDaysAgo) {
        setStartDate(dateDaysAgo(7));
        setEndDate("");
      }
    }
  };

  const togglePickedSymbol = (sym: InitialDownloadSymbol) => {
    setPickedSymbols(prev => (
      prev.some(s => s.instrumentId === sym.instrumentId)
        ? prev.filter(s => s.instrumentId !== sym.instrumentId)
        : [...prev, sym]
    ));
  };

  const retryFailedCrypto = async () => {
    const ids = failedCryptoSources.map(s => s.source.sourceId);
    if (!ids.length) return;
    setRetryingSources(true);
    setProblem(null);
    try {
      await marketCall(ctx, "write_source", { operation: { op: "test", sources: [ids[0]!, ...ids.slice(1)] } });
      onRefresh();
      loadLists();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setRetryingSources(false);
    }
  };

  const startDownload = async () => {
    if (!canStartHistory) return;
    setBusy(true);
    setProblem(null);
    knownDoneJobsRef.current = new Set(jobs.filter(j => j.state === "completed").map(j => j.jobId));
    try {
      const rawKinds = applyPriceBasisToKinds(chosenDownload.map(k => k.fetchKind), priceBasis, showPriceBasis);
      const data = listOf<NonNullable<FetchInput["data"]>>(rawKinds, 1, 20);
      const req: Record<string, unknown> = {
        data,
        start: startDate || null,
        end: endDate || null,
        billing: estimate?.paidRequired ? "paid" : "free",
      };
      if (targetTab === "symbols") {
        req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(pickedSymbols.map(s => s.instrumentId), 1, 10000);
      } else if (pickedList?.kind === "index" && pickedList.indexSymbol) {
        req.index = { symbol: pickedList.indexSymbol };
      } else if (pickedList?.kind === "market") {
        req.market = pickedList.id;
        if (includeDelisted && pickedList.supportsDelisted) req.includeInactive = true;
      } else if (pickedList?.kind === "screen" && resolvedScreenSymbols && resolvedScreenSymbols.length) {
        req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(resolvedScreenSymbols, 1, 10000);
      } else if (pickedList?.symbols && pickedList.symbols.length) {
        req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(pickedList.symbols, 1, 10000);
      } else {
        setProblem(t("No instruments match this screen"));
        return;
      }
      await createClient(ctx).fetch(req as FetchInput);
      setDownloadSubmitted(true);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const controlJob = async (op: "cancel" | "resume", jobId: string) => {
    setProblem(null);
    try {
      await panelCall(ctx, op, { jobId });
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const inlineDownloadTasks = useMemo(() => {
    const finished = new Set<string>();
    if (downloadSubmitted) {
      for (const j of jobs) {
        if (j.state === "completed" && !knownDoneJobsRef.current.has(j.jobId)) {
          finished.add(j.jobId);
        }
      }
    }
    return tasksOf(jobs, finished).filter(task => task.state !== "cancelled");
  }, [jobs, downloadSubmitted]);

  const datePresets = [
    { id: "7d", label: t("7D"), value: dateDaysAgo(7) },
    { id: "30d", label: t("30D"), value: dateDaysAgo(30) },
    { id: "90d", label: t("90D"), value: dateDaysAgo(90) },
    { id: "1y", label: t("1Y"), value: dateYearsAgo(1) },
    { id: "5y", label: t("5Y"), value: dateYearsAgo(5) },
    { id: "max", label: t("Max"), value: "" },
  ];

  const renderListGroup = (title: string, items: PickedList[]) => items.length > 0 ? <Fragment key={title}>
    <div className="tx-menu-label">{title}</div>
    {items.map(item => <div key={item.key} className="mkb-dp-pick" role="option" aria-selected={pickedList?.key === item.key}
      data-on={pickedList?.key === item.key ? "" : undefined} onClick={() => setPickedList(item)}>
      <span className="mkb-dp-pick-label" title={item.label}>{item.label}</span>
      {item.count != null && <span className="mkb-num">{num(item.count, 0)}</span>}
    </div>)}
  </Fragment> : null;

  const hasVisibleLists = allGroups.wlItems.length + allGroups.screenItems.length
    + allGroups.idxItems.length + allGroups.equityItems.length + allGroups.cryptoItems.length > 0;
  const pickedIdSet = useMemo(() => new Set(pickedSymbols.map(s => s.instrumentId)), [pickedSymbols]);

  return <div className="mkb-dp-get-shell">
    <div className="mkb-dp-modebar">
      <TxSegmented size="sm" value={mode} onChange={next => { setMode(next); setProblem(null); }} label={t("Mode")} options={[
        { value: "history" as const, label: t("Download history") },
        { value: "record" as const, label: t("Live recording") },
      ]} />
    </div>
    {listsLoading ? (
      <div className="mkb-dp-loading"><TxEmpty title={t("Loading…")} /></div>
    ) : listsError ? (
      <div className="mkb-dp-loading">
        <TxEmpty title={t("Couldn't load")} text={listsError}
          action={<TxButton size="sm" onClick={() => loadLists()}><span>{t("Retry")}</span></TxButton>} />
      </div>
    ) : mode === "history" ? (
      <div className="mkb-dp-hist-grid">
        <section className="mkb-dp-get-col">
          <div className="mkb-dp-target-head">
            <h3>{t("Target")}</h3>
            <TxSegmented
              size="sm"
              label={t("Target")}
              value={targetTab}
              onChange={next => { setTargetTab(next); setProblem(null); }}
              options={[
                { value: "symbols" as const, label: t("Symbols") },
                { value: "lists" as const, label: t.c("download", "Lists") },
              ]}
            />
          </div>
          {targetTab === "symbols" ? (
            <div className="mkb-dp-sym-split">
              <div className="mkb-dp-find">
                <TxSearch value={symQuery} onValueChange={setSymQuery} placeholder={t("Search symbols…")} />
              </div>
              {symQuery.trim() && (
                <div className="mkb-dp-search-hits" data-compact={pickedSymbols.length > 0 ? "true" : undefined} role="listbox" aria-label={t("Search results")}>
                  {symHits.length > 0 ? symHits.map(hit => {
                    const selected = pickedIdSet.has(hit.instrumentId);
                    return (
                      <div key={hit.instrumentId} className="mkb-dp-pick" role="option" aria-selected={selected}
                        data-on={selected ? "" : undefined} onClick={() => togglePickedSymbol(hit)}>
                        <span className="mkb-dp-pick-label" title={hit.label}>{hit.label}</span>
                        <span className="mkb-dp-hit-meta">
                          <span>{symbolVenueBadge(hit)}</span>
                          {selected && <TxIcon name="check" />}
                        </span>
                      </div>
                    );
                  }) : <TxEmpty title={t("No matches")} />}
                </div>
              )}
              <div className="mkb-dp-picked-sec">
                <div className="mkb-dp-picked-bar">
                  <span>{t("Selected ({n})", { n: pickedSymbols.length })}</span>
                  {pickedSymbols.length > 0 && (
                    <TxButton size="sm" variant="quiet" onClick={() => setPickedSymbols([])}>
                      <span>{t("Clear")}</span>
                    </TxButton>
                  )}
                </div>
                <div className="mkb-dp-picked-list">
                  {pickedSymbols.length > 0 ? pickedSymbols.map(sym => (
                    <div key={sym.instrumentId} className="mkb-dp-picked-row">
                      <span className="sym" title={sym.label}>{sym.label}</span>
                      <span className="ven">{symbolVenueBadge(sym)}</span>
                      <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => togglePickedSymbol(sym)} />
                    </div>
                  )) : !symQuery.trim() ? (
                    <TxEmpty title={t("Search to add symbols")} />
                  ) : null}
                </div>
              </div>
            </div>
          ) : (
            <>
              <div className="mkb-dp-list" role="listbox" aria-label={t.c("download", "Lists")}>
                {hasVisibleLists || failedCryptoSources.length > 0 ? <>
                  {renderListGroup(t("My watchlists"), allGroups.wlItems)}
                  {renderListGroup(t("Screens"), allGroups.screenItems)}
                  {renderListGroup(t("Index members, with history"), allGroups.idxItems)}
                  {renderListGroup(t("Equity markets"), allGroups.equityItems)}
                  {(allGroups.cryptoItems.length > 0 || failedCryptoSources.length > 0) && (
                    <Fragment>
                      <div className="tx-menu-label">{t("Crypto exchanges")}</div>
                      {allGroups.cryptoItems.map(item => (
                        <div key={item.key} className="mkb-dp-pick" role="option" aria-selected={pickedList?.key === item.key}
                          data-on={pickedList?.key === item.key ? "" : undefined} onClick={() => setPickedList(item)}>
                          <span className="mkb-dp-pick-label" title={item.label}>{item.label}</span>
                          {item.count != null && <span className="mkb-num">{num(item.count, 0)}</span>}
                        </div>
                      ))}
                      {failedCryptoSources.length > 0 && (
                        <div className="mkb-dp-failed-box" role="status">
                          <div
                            className="mkb-dp-failed-row"
                            title={failedCryptoSources.map(s => `${t(s.source.name)}: ${sourceErrorHint(s) ?? t("Unreachable")}`).join("\n")}
                          >
                            <TxIcon name="alert" />
                            <span className="mkb-dp-failed-names">
                              {t("{venues} unreachable", { venues: failedCryptoSources.map(s => t(s.source.name)).join(", ") })}
                            </span>
                          </div>
                          <div className="mkb-dp-failed-acts">
                            <TxButton size="sm" variant="quiet" loading={retryingSources} onClick={() => void retryFailedCrypto()}>
                              <span>{t("Retry")}</span>
                            </TxButton>
                            <TxButton size="sm" variant="quiet" onClick={() => ctx.platform?.settings?.open("general")}>
                              <span>{t("Network settings")}</span>
                            </TxButton>
                          </div>
                        </div>
                      )}
                    </Fragment>
                  )}
                </> : <TxEmpty title={t("No enabled source covers it")} />}
              </div>
              {pickedList?.supportsDelisted && <div className="mkb-dp-delisted">
                <label className="mkb-dp-kind-row">
                  <TxCheckbox checked={includeDelisted} onCheckedChange={setIncludeDelisted} name={t("Include delisted")} />
                  <span className="n">{t("Include delisted")}</span><span className="s" /><span className="h" />
                </label>
              </div>}
            </>
          )}
        </section>

        <section className="mkb-dp-get-col">
          <div className="mkb-dp-col-scroll">
            <div className="mkb-dp-section">
              <div className="mkb-h"><h3>{t("Data kinds")}</h3></div>
              {offeredDownload.length > 0 ? (
                <div className="mkb-dp-kind-list">
                  {offeredDownload.map(k => (
                    <label key={k.id} className="mkb-dp-kind-row" title={`${k.label} · ${k.sourceName}${k.depthLabel ? ` · ${k.depthLabel}` : ""}`}>
                      <TxCheckbox checked={Boolean(selectedKinds[k.id])} name={k.label}
                        onCheckedChange={next => toggleDownloadKind(k.id, next)} />
                      <span className="n">{k.label}</span>
                      <span className="s">{k.sourceName}</span>
                      <span className="h mkb-num">{k.depthLabel}</span>
                    </label>
                  ))}
                </div>
              ) : (
                <TxEmpty title={targetTab === "symbols" && pickedSymbols.length === 0 ? t("Pick one or more symbols") : t("No enabled source covers it")} />
              )}
              {showPriceBasis && (
                <div className="mkb-dp-basis-row">
                  <span className="mkb-dp-basis-label">{t("Price basis")}</span>
                  <TxSegmented
                    size="sm"
                    label={t("Price basis")}
                    value={priceBasis}
                    onChange={next => setPriceBasis(next as PriceBasisOption)}
                    options={[
                      { value: "last" as const, label: t("Last") },
                      { value: "mark" as const, label: t("Mark price") },
                      { value: "index" as const, label: t("Index price") },
                    ]}
                  />
                </div>
              )}
            </div>

            <div className="mkb-dp-section">
              <div className="mkb-h"><h3>{t("Date range")}</h3></div>
              <div className="mkb-dp-range-wrap">
                <div className="mkb-dp-presets">
                  {datePresets.map(p => (
                    <TxButton
                      key={p.id}
                      size="sm"
                      variant={!endDate && startDate === p.value ? "default" : "quiet"}
                      onClick={() => { setStartDate(p.value); setEndDate(""); }}
                    >
                      <span>{p.label}</span>
                    </TxButton>
                  ))}
                </div>
                <div className="mkb-dp-period-row">
                  <TxInput type="date" className="mkb-num" value={startDate} onChange={e => setStartDate(e.target.value)}
                    aria-label={t("From")} />
                  <span>→</span>
                  <TxInput type="date" className="mkb-num" value={endDate} onChange={e => setEndDate(e.target.value)}
                    aria-label={t("To")} />
                </div>
              </div>

              <div className="mkb-dp-est-card">
                <div className="mkb-dp-est-row">
                  <span>{t("Target")}</span>
                  <span className="mkb-dp-est-target" title={targetSummaryLabel}>{targetSummaryLabel}</span>
                </div>
                <div className="mkb-dp-est-row">
                  <span>{t("Estimated size")}</span>
                  <span className="mkb-num">{(estimating || resolvingScreen) ? t("Estimating…") : estimate ? formatBytes(estimate.estimatedBytes) : "—"}</span>
                </div>
                <div className="mkb-dp-est-row">
                  <span>{t("Free on disk")}</span>
                  <span className="mkb-num">{disk ? formatBytes(disk.free) : "—"}</span>
                </div>
                <div className="mkb-dp-est-row">
                  <span>{t("Estimated time")}</span>
                  <span className="mkb-num">{(estimating || resolvingScreen) ? t("Estimating…") : estimate?.estimatedSeconds != null ? formatDuration(estimate.estimatedSeconds) : "—"}</span>
                </div>
                {estimate?.estimatedCostUsd != null && (
                  <div className="mkb-dp-est-row">
                    <span>{t("Estimated cost")}</span>
                    <span className="mkb-num">${estimate.estimatedCostUsd.toFixed(2)}</span>
                  </div>
                )}
              </div>

              {screenEmpty && <div className="mkb-dp-warn" role="status">
                <span className="mkb-dp-warn-item">{t("No instruments match this screen")}</span>
              </div>}
              {estimateError && <div className="mkb-fail"><span className="mkb-fixing">{estimateError}</span></div>}
              {estimateWarnings.length > 0 && <div className="mkb-dp-warn" role="status">
                <span className="mkb-dp-warn-title">{t("Some kinds cannot be downloaded")}</span>
                {estimateWarnings.map((f, idx) => (
                  <span key={`${f.kind}-${idx}`} className="mkb-dp-warn-item">{f.problem.message}</span>
                ))}
              </div>}
              {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}

              <div className="mkb-dp-cta">
                <TxButton variant="primary" loading={busy} disabled={!canStartHistory} onClick={() => void startDownload()}>
                  <TxIcon name="download" />
                  <span>{effectiveCount != null && effectiveCount > 0 ? t("Download ({n})", { n: effectiveCount }) : t("Start download")}</span>
                </TxButton>
              </div>

              {(inlineDownloadTasks.length > 0 || downloadSubmitted) && (
                <div className="mkb-dp-inline-jobs">
                  <div className="mkb-dp-inline-jobs-head">
                    <span>{t("Download tasks")}</span>
                    <TxButton size="sm" variant="quiet" onClick={onViewLibrary}>
                      <span>{t("View in Library")}</span>
                    </TxButton>
                  </div>
                  {inlineDownloadTasks.length === 0 ? (
                    <TxProgress value={null} label={t("Starting download…")} />
                  ) : inlineDownloadTasks.map(task => (
                    <div key={task.id} className="mkb-dp-job">
                      <div className="l1">
                        <span className="what">{task.title}</span>
                        {(task.state === "interrupted" || task.state === "waiting") && (
                          <TxButton size="sm" variant="quiet" onClick={() => void controlJob("resume", task.id)}><span>{t("Resume")}</span></TxButton>
                        )}
                        {task.state !== "done" && task.state !== "failed" && (
                          <TxButton size="sm" variant="quiet" onClick={() => void controlJob("cancel", task.id)}><span>{t("Cancel")}</span></TxButton>
                        )}
                      </div>
                      <TxProgress value={task.state === "done" ? 100 : (task.done / Math.max(1, task.total)) * 100} />
                      <div className="l3">
                        <span className="mkb-num">{task.done} / {task.total}</span>
                        <span className="jst">{task.text || task.detail}</span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </section>
      </div>
    ) : (
      <LiveRecordingTab lists={lists} recordings={recordings} disk={disk} onRefresh={onRefresh} />
    )}
  </div>;
}
