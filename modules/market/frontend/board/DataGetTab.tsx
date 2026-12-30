/* Market Data panel · Get data tab orchestrator: composes Target pane, Data kinds section
   (preserving `"fundamentals"` group extension point for D1), Estimate/Execute section,
   Live recording shell, and the paid fetch confirmation view. */
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { ModuleContextProvider, ModuleView, TxButton, TxEmpty, TxSegmented, type Json } from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, panelCall, type JobRow } from "../panel/data";
import {
  availablePriceBases,
  capabilitiesFor,
  capabilitiesForSymbol,
  dateDaysAgo,
  dateYearsAgo,
  groupsOfCapabilities,
  isValidDateRange,
  mergeCapabilities,
  recommendedShortDaysForCapability,
  supportsPriceBasisFromCaps,
  VENUE_LABELS,
  type GetListsPayload,
  type GetMode,
  type InitialDownloadSymbol,
  type LiveSourceRow,
  type MarketCapabilities,
  type PickedList,
  type PriceBasisOption,
  type RecordingRow,
  type TargetTab,
} from "./dataPanelShared";
import { DataGetEstimateSection, needsSecContactEmailHint } from "./DataGetEstimateSection";
import {
  DataGetKindsSection,
  type DataGetGroupExtensions,
  type FundamentalsOverrideMap,
} from "./DataGetKindsSection";
import {
  DataGetTargetPane,
  defaultPickedList,
  formatTargetSummaryLabel,
  groupListsForTargetPane,
} from "./DataGetTargetPane";
import { LiveRecordingTab } from "./LiveRecordingTab";
import { isEnabledSourceBroken } from "./sourceHealth";
import { useDataGetDownload } from "./useDataGetDownload";

export {
  checkedCoveringTf,
  DATA_GET_GROUP_ORDER,
  FUNDAMENTALS_GROUP_ID,
  type CapabilityGroupExtensionContext,
  type CapabilityGroupSlots,
  type DataGetGroupExtensions,
} from "./DataGetKindsSection";

export function DataGetTab({
  recordings,
  sources,
  jobs,
  active = true,
  initialMode,
  onModeChange,
  initialDownloadSymbol,
  onConsumeInitialDownloadSymbol,
  onViewLibrary,
  onRefresh,
  groupExtensions,
}: {
  recordings: RecordingRow[];
  sources: LiveSourceRow[];
  jobs: JobRow[];
  active?: boolean;
  initialMode?: GetMode;
  onModeChange?: (mode: GetMode) => void;
  initialDownloadSymbol?: InitialDownloadSymbol | null;
  onConsumeInitialDownloadSymbol?: () => void;
  onViewLibrary: () => void;
  onRefresh: () => void;
  groupExtensions?: DataGetGroupExtensions;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [mode, setMode] = useState<GetMode>(initialMode ?? "history");
  useEffect(() => {
    if (initialMode) setMode(initialMode);
  }, [initialMode]);
  const [targetTab, setTargetTab] = useState<TargetTab>("lists");
  const [lists, setLists] = useState<GetListsPayload | null>(null);
  const [listsLoading, setListsLoading] = useState(true);
  const [listsError, setListsError] = useState<string | null>(null);
  const [disk, setDisk] = useState<{ drive: string; free: number } | null>(null);

  const [pickedSymbols, setPickedSymbols] = useState<InitialDownloadSymbol[]>([]);
  const [pickedList, setPickedList] = useState<PickedList | null>(null);
  const [screenTargets, setScreenTargets] = useState<{ screenId: string; symbols: string[]; count: number } | null>(null);
  const [resolvingScreen, setResolvingScreen] = useState(false);

  const [liveCaps, setLiveCaps] = useState<{ targetKey: string; caps: MarketCapabilities } | null>(null);
  const [selectedKinds, setSelectedKinds] = useState<Record<string, boolean>>({});
  const [priceBasis, setPriceBasis] = useState<PriceBasisOption>("last");
  const [includeDelisted, setIncludeDelisted] = useState(false);
  const [startDate, setStartDate] = useState(() => dateYearsAgo(5));
  const [endDate, setEndDate] = useState(() => dateDaysAgo(0));
  const userEditedStartRef = useRef(false);
  const autoShortDaysRef = useRef<number | null>(null);
  const capsReqIdRef = useRef(0);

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

  const allGroups = useMemo(() => groupListsForTargetPane(lists), [lists]);

  const failedCryptoSources = useMemo(
    () => sources.filter(s => s.source.sourceId in VENUE_LABELS && isEnabledSourceBroken(s)),
    [sources],
  );

  useEffect(() => {
    if (!lists || pickedList) return;
    setPickedList(defaultPickedList(allGroups));
  }, [lists, pickedList, allGroups]);

  const resolvedScreenSymbols = targetTab === "lists" && pickedList?.kind === "screen" && screenTargets?.screenId === pickedList.id
    ? screenTargets.symbols : null;

  // Query exact backend Scheme A capabilities (with startDate-aware coveredBy and mixed counts) for active target.
  const activeSymbolList = useMemo<string[] | null>(() => {
    if (targetTab === "symbols") return pickedSymbols.length > 0 ? pickedSymbols.map(s => s.instrumentId) : null;
    if (!pickedList) return null;
    if (pickedList.kind === "watchlist" && pickedList.symbols?.length) return pickedList.symbols;
    if (pickedList.kind === "screen" && resolvedScreenSymbols?.length) return resolvedScreenSymbols;
    return null;
  }, [targetTab, pickedSymbols, pickedList, resolvedScreenSymbols]);

  const activeMarketCapKey = useMemo<string | null>(() => {
    if (targetTab !== "lists" || !pickedList || activeSymbolList) return null;
    if (pickedList.venue && pickedList.venue.toLowerCase().startsWith("mt5:")) return pickedList.venue;
    if (pickedList.id.startsWith("crypto:")) return pickedList.id;
    return pickedList.market;
  }, [targetTab, pickedList, activeSymbolList]);

  const capsTargetKey = useMemo(() => (
    activeSymbolList ? `syms:${activeSymbolList.join(",")}` : activeMarketCapKey ? `mkt:${activeMarketCapKey}` : ""
  ), [activeSymbolList, activeMarketCapKey]);

  useEffect(() => {
    if (!active || mode !== "history") return;
    if (!capsTargetKey) {
      capsReqIdRef.current += 1;
      setLiveCaps(null);
      return;
    }
    const seq = ++capsReqIdRef.current;
    const reqKey = capsTargetKey;
    const payload: Record<string, unknown> = { start: startDate || null };
    if (activeSymbolList) payload.symbols = activeSymbolList;
    else if (activeMarketCapKey) payload.market = activeMarketCapKey;
    void panelCall<{ capabilities: MarketCapabilities }>(ctx, "capabilities", payload)
      .then(res => {
        if (capsReqIdRef.current === seq) setLiveCaps({ targetKey: reqKey, caps: res.capabilities });
      })
      .catch(() => {
        if (capsReqIdRef.current === seq) setLiveCaps(null);
      });
    return () => { capsReqIdRef.current += 1; };
  }, [active, ctx, mode, capsTargetKey, activeSymbolList, activeMarketCapKey, startDate]);

  const fallbackHistoryCaps = useMemo<MarketCapabilities>(() => {
    if (targetTab === "symbols") {
      if (pickedSymbols.length === 0) return { downloadKinds: [], groups: [], recordKinds: [], priceBases: ["last"] };
      return mergeCapabilities(pickedSymbols.map(s => capabilitiesForSymbol(lists, s)));
    }
    return capabilitiesFor(lists, pickedList);
  }, [lists, targetTab, pickedSymbols, pickedList]);

  const activeHistoryCaps = liveCaps?.targetKey === capsTargetKey ? liveCaps.caps : fallbackHistoryCaps;
  const capabilityGroups = useMemo(() => groupsOfCapabilities(activeHistoryCaps), [activeHistoryCaps]);
  const offeredDownload = activeHistoryCaps.downloadKinds;
  const priceBasisChoices = useMemo(() => availablePriceBases(activeHistoryCaps), [activeHistoryCaps]);
  const showPriceBasis = supportsPriceBasisFromCaps(activeHistoryCaps);
  const canIncludeDelisted = targetTab === "lists" && pickedList?.kind === "market" && Boolean(activeHistoryCaps.supportsDelisted ?? pickedList?.supportsDelisted);

  const targetSig = targetTab === "symbols"
    ? `sym:${pickedSymbols.map(s => s.instrumentId).join(",")}`
    : `list:${pickedList?.key ?? ""}`;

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
      const prevKeys = Object.keys(prev).filter(k => prev[k]);
      const nextKeys = Object.keys(next);
      if (prevKeys.length === nextKeys.length && nextKeys.every(k => prev[k])) return prev;
      return next;
    });
    if (!canIncludeDelisted) setIncludeDelisted(false);
    if (!priceBasisChoices.includes(priceBasis)) setPriceBasis("last");
  }, [targetSig, canIncludeDelisted, offeredDownload, priceBasisChoices, priceBasis]);

  const chosenDownload = useMemo(
    () => offeredDownload.filter(k => selectedKinds[k.id]),
    [offeredDownload, selectedKinds],
  );
  const chosenDownloadKey = chosenDownload.map(k => k.id).join(",");

  const dateRangeValid = isValidDateRange(startDate, endDate);
  const effectiveCount = targetTab === "symbols"
    ? pickedSymbols.length
    : pickedList?.kind === "screen"
      ? (resolvedScreenSymbols ? resolvedScreenSymbols.length : null)
      : (pickedList?.count ?? null);
  const screenEmpty = targetTab === "lists" && pickedList?.kind === "screen"
    && !resolvingScreen && resolvedScreenSymbols !== null && resolvedScreenSymbols.length === 0;

  const targetSummaryLabel = useMemo(
    () => formatTargetSummaryLabel({ targetTab, pickedSymbols, pickedList, resolvingScreen, effectiveCount }),
    [targetTab, pickedSymbols, pickedList, resolvingScreen, effectiveCount],
  );

  const handleApplyTrimStart = useCallback((nextDay: string) => {
    userEditedStartRef.current = true;
    setStartDate(nextDay);
  }, []);

  const download = useDataGetDownload({
    ctx,
    active,
    mode,
    sources,
    jobs,
    targetTab,
    targetSig,
    pickedSymbols,
    pickedList,
    resolvedScreenSymbols,
    resolvingScreen,
    activeSymbolList,
    chosenDownload,
    chosenDownloadKey,
    priceBasis,
    showPriceBasis,
    includeDelisted,
    canIncludeDelisted,
    startDate,
    endDate,
    dateRangeValid,
    onApplyTrimStart: handleApplyTrimStart,
    onRefresh,
  });

  const { setProblem } = download;

  useEffect(() => {
    if (!initialDownloadSymbol) return;
    setMode("history");
    onModeChange?.("history");
    setTargetTab("symbols");
    setPickedSymbols(prev => (
      prev.some(s => s.instrumentId === initialDownloadSymbol.instrumentId)
        ? prev
        : [...prev, initialDownloadSymbol]
    ));
    setProblem(null);
    onConsumeInitialDownloadSymbol?.();
  }, [initialDownloadSymbol, onConsumeInitialDownloadSymbol, setProblem]);

  // Keep screen target symbols resolved for saved screens
  useEffect(() => {
    if (!active) return;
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
  }, [active, ctx, targetTab, pickedList?.kind, pickedList?.id, setProblem]);

  // Automatically shorten initial range for high-frequency / tick kinds (7D for 1s/trades, 30D for 5s-30s, 90D for quotes)
  // unless the user has manually edited the start date.
  const toggleDownloadKind = (kindId: string, next: boolean) => {
    setSelectedKinds(prev => ({ ...prev, [kindId]: next }));
    if (next && !userEditedStartRef.current) {
      const cap = offeredDownload.find(k => k.id === kindId);
      const shortDays = cap ? recommendedShortDaysForCapability(cap) : null;
      if (shortDays != null && (autoShortDaysRef.current == null || shortDays < autoShortDaysRef.current)) {
        autoShortDaysRef.current = shortDays;
        setStartDate(dateDaysAgo(shortDays));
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

  const basisScopeLabel = activeHistoryCaps.priceBasisLabels?.[priceBasis];

  const financialsCap = useMemo(
    () => chosenDownload.find(k => k.id === "financials") ?? null,
    [chosenDownload],
  );
  const financialsSelected = financialsCap !== null;

  // Exclude unconfigured paid/required-key and unsubscribed sources from the fetch override dropdown.
  const usableOverrideSources = useMemo(
    () => download.overrideSourceChoices.filter(
      s => !(s.credentials === "required" && !s.keyConfigured) && s.state !== "unsubscribed",
    ),
    [download.overrideSourceChoices],
  );

  const { sourceOverride, setSourceOverride } = download;
  useEffect(() => {
    if (sourceOverride && !usableOverrideSources.some(s => s.source.sourceId === sourceOverride)) {
      setSourceOverride("");
    }
  }, [sourceOverride, usableOverrideSources, setSourceOverride]);

  const showSecEmailHint = useMemo(
    () => needsSecContactEmailHint({
      sources,
      scopeHints: download.scopeHints,
      financialsSelected,
      sourceOverride,
      financialsSourceId: financialsCap?.sourceId ?? null,
    }),
    [sources, download.scopeHints, financialsSelected, sourceOverride, financialsCap],
  );

  const fundamentalsOverride = useMemo<FundamentalsOverrideMap | null>(() => {
    const activeSrc = sourceOverride
      ? sources.find(s => s.source.sourceId === sourceOverride)
      : undefined;
    if (!activeSrc) return null;
    const out: FundamentalsOverrideMap = {};
    for (const kind of ["financials", "shares"] as const) {
      const cov = activeSrc.coverage.find(c => c.kind === kind);
      if (!cov) continue;
      const filingDateNote = cov.statutoryLag && !cov.pointInTime
        ? t("Statutory lag")
        : cov.pointInTime
          ? t("Real filing dates")
          : null;
      out[kind] = { sourceName: t(activeSrc.source.name), filingDateNote };
    }
    return Object.keys(out).length > 0 ? out : null;
  }, [sources, sourceOverride]);

  const openSecSettings = useCallback(() => {
    if (ctx.platform?.panels?.openTarget) {
      void ctx.platform.panels.openTarget({ module: "market", panelType: "main", objectId: "source:sec" });
    } else {
      ctx.platform?.settings?.open("sources");
    }
  }, [ctx]);

  return (
    <div className="mkb-dp-get-shell">
      <div className="mkb-dp-modebar">
        <TxSegmented size="sm" value={mode} onChange={next => { setMode(next); onModeChange?.(next); setProblem(null); }} label={t("Mode")} options={[
          { value: "history" as const, label: t("Download history") },
          { value: "record" as const, label: t("Live recording") },
        ]} />
      </div>
      {listsLoading ? (
        <div className="mkb-dp-loading"><TxEmpty title={t("Loading…")} /></div>
      ) : listsError ? (
        <div className="mkb-dp-loading">
          <TxEmpty
            title={t("Couldn't load")}
            text={listsError}
            action={<TxButton size="sm" onClick={() => loadLists()}><span>{t("Retry")}</span></TxButton>}
          />
        </div>
      ) : mode === "history" ? (
        <div className="mkb-dp-hist-grid">
          <DataGetTargetPane
            active={active}
            targetTab={targetTab}
            onTargetTabChange={setTargetTab}
            pickedSymbols={pickedSymbols}
            onTogglePickedSymbol={togglePickedSymbol}
            onClearPickedSymbols={() => setPickedSymbols([])}
            allGroups={allGroups}
            pickedList={pickedList}
            onPickList={setPickedList}
            failedCryptoSources={failedCryptoSources}
            canIncludeDelisted={canIncludeDelisted}
            includeDelisted={includeDelisted}
            onIncludeDelistedChange={setIncludeDelisted}
            onRefresh={onRefresh}
            onReloadLists={loadLists}
            onError={setProblem}
          />
          <section className="mkb-dp-get-col">
            <div className="mkb-dp-col-scroll">
              <DataGetKindsSection
                capabilityGroups={capabilityGroups}
                selectedKinds={selectedKinds}
                showPriceBasis={showPriceBasis}
                priceBasis={priceBasis}
                priceBasisChoices={priceBasisChoices}
                basisScopeLabel={basisScopeLabel}
                emptyMessage={targetTab === "symbols" && pickedSymbols.length === 0
                  ? t("Pick one or more symbols")
                  : t("No enabled source covers it")}
                onPriceBasisChange={setPriceBasis}
                onToggleKind={toggleDownloadKind}
                fundamentalsOverride={fundamentalsOverride}
                groupExtensions={groupExtensions}
              />
              <DataGetEstimateSection
                startDate={startDate}
                endDate={endDate}
                dateRangeValid={dateRangeValid}
                onStartDateChange={next => { userEditedStartRef.current = true; setStartDate(next); }}
                onEndDateChange={setEndDate}
                onApplyDatePreset={(startValue, todayStr) => {
                  userEditedStartRef.current = true;
                  setStartDate(startValue);
                  setEndDate(todayStr);
                }}
                overrideSourceChoices={usableOverrideSources}
                sourceOverride={sourceOverride}
                onSourceOverrideChange={setSourceOverride}
                financialsSelected={financialsSelected}
                showSecEmailHint={showSecEmailHint}
                onOpenSecSettings={openSecSettings}
                targetSummaryLabel={targetSummaryLabel}
                estimate={download.estimate}
                estimating={download.estimating}
                resolvingScreen={resolvingScreen}
                disk={disk}
                depthConflicts={download.depthConflicts}
                onApplyDepthConflictOption={download.applyDepthConflictOption}
                screenEmpty={screenEmpty}
                estimateError={download.estimateError}
                estimateWarnings={download.estimateWarnings}
                problem={download.problem}
                busy={download.busy}
                canStartHistory={download.canStartHistory}
                effectiveCount={effectiveCount}
                onStartDownload={() => void download.startDownload()}
                inlineDownloadTasks={download.inlineDownloadTasks}
                downloadSubmitted={download.downloadSubmitted}
                onViewLibrary={onViewLibrary}
                onControlJob={(op, id, billing) => void download.controlJob(op, id, billing)}
              />
            </div>
          </section>
        </div>
      ) : (
        <LiveRecordingTab lists={lists} recordings={recordings} sources={sources} disk={disk} onRefresh={onRefresh} />
      )}

      {download.fetchConfirmProps && (
        <ModuleView
          context={ctx}
          id="market.fetch_confirm"
          props={download.fetchConfirmProps as Json}
          on={download.confirmHandlers}
        />
      )}
    </div>
  );
}
