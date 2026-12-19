/* Market Data panel · Get data tab: 4 semantic capability groups, Scheme A mixed selection with batch splitting,
   race-safe estimate & paid confirmation dialog, date-range validation, and Live recording shell. */
import { Fragment, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  ModuleContextProvider, TxButton, TxCheckbox, TxDialog, TxEmpty, TxIcon, TxIconButton,
  TxInput, TxProgress, TxSearch, TxSegmented,
} from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import {
  errorText, formatBytes, listOf, marketCall, panelCall, tasksOf,
  type FetchInput, type FetchKind, type JobRow,
} from "../panel/data";
import {
  applyPriceBasisToKinds, availablePriceBases, basisLabel, capabilitiesFor, capabilitiesForSymbol,
  collectPaidSources, dateDaysAgo, dateYearsAgo, formatDuration, groupsOfCapabilities, instrumentToSymbol,
  isValidDateRange, mergeCapabilities, splitBatchKindsByBilling, supportsPriceBasisFromCaps,
  symbolVenueBadge, VENUE_LABELS,
  type GetListsPayload, type GetMode, type InitialDownloadSymbol, type LiveSourceRow,
  type MarketCapabilities, type PickedList, type PriceBasisOption, type RecordingRow, type TargetTab,
} from "./dataPanelShared";
import { num } from "./format";
import { LiveRecordingTab } from "./LiveRecordingTab";
import { isEnabledSourceBroken, sourceErrorHint } from "./sourceHealth";

interface PaidConfirmState {
  freeBatches: FetchInput[];
  paidBatches: FetchInput[];
  estimatedCostUsd: number | null;
  estimatedBytes: number;
  estimatedSeconds: number | null;
  paidSources: string[];
}

const BAR_TF_MINUTES: Record<string, number> = {
  "1m": 1,
  "5m": 5,
  "15m": 15,
  "30m": 30,
  "1h": 60,
  "4h": 240,
};

function checkedCoveringTf(
  item: { id: string; fetchKind: FetchKind; coveredBy?: string | null; earliestNs?: number | null },
  allBarItems: readonly { id: string; fetchKind: FetchKind; earliestNs?: number | null }[],
  selectedKinds: Record<string, boolean>,
): string | null {
  if (item.fetchKind.kind !== "bars") return null;
  const tf = item.fetchKind.timeframe;
  if (!tf || !(tf in BAR_TF_MINUTES)) return null;
  if (item.coveredBy && selectedKinds[`bars:${item.coveredBy}`]) return item.coveredBy;
  const step = BAR_TF_MINUTES[tf]!;
  let best: { tf: string; mins: number } | null = null;
  for (const other of allBarItems) {
    if (!selectedKinds[other.id] || other.fetchKind.kind !== "bars") continue;
    const fineTf = other.fetchKind.timeframe;
    if (!fineTf || !(fineTf in BAR_TF_MINUTES)) continue;
    const fineMins = BAR_TF_MINUTES[fineTf]!;
    if (fineMins >= step || step % fineMins !== 0) continue;
    if (item.earliestNs != null && other.earliestNs != null && other.earliestNs > item.earliestNs) continue;
    if (!best || fineMins < best.mins) best = { tf: fineTf, mins: fineMins };
  }
  return best ? best.tf : null;
}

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
  const [liveCaps, setLiveCaps] = useState<{ targetKey: string; caps: MarketCapabilities } | null>(null);
  const [selectedKinds, setSelectedKinds] = useState<Record<string, boolean>>({});
  const [priceBasis, setPriceBasis] = useState<PriceBasisOption>("last");
  const [includeDelisted, setIncludeDelisted] = useState(false);
  const [startDate, setStartDate] = useState(() => dateYearsAgo(5));
  const [endDate, setEndDate] = useState(() => dateDaysAgo(0));
  const [disk, setDisk] = useState<{ drive: string; free: number } | null>(null);
  const [estimate, setEstimate] = useState<ContractTypes["estimate_fetch"]["output"] | null>(null);
  const [estimateSig, setEstimateSig] = useState<string>("");
  const [estimateError, setEstimateError] = useState<string | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [screenTargets, setScreenTargets] = useState<{ screenId: string; symbols: string[]; count: number } | null>(null);
  const [resolvingScreen, setResolvingScreen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [retryingSources, setRetryingSources] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [downloadSubmitted, setDownloadSubmitted] = useState(false);
  const [paidConfirm, setPaidConfirm] = useState<PaidConfirmState | null>(null);
  const knownDoneJobsRef = useRef<Set<string>>(new Set());
  const estReqIdRef = useRef(0);
  const symReqIdRef = useRef(0);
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
        supportsDelisted: w.supportsDelisted, capabilities: w.capabilities,
      }));
    const screenItems: PickedList[] = (lists?.screens ?? []).map(sc => ({
      key: `screen:${sc.id}`, label: sc.name, count: null, market: sc.market, kind: "screen",
      id: sc.id, targetMarket: sc.targetMarket ?? null, symbols: sc.symbols ?? undefined,
      venue: sc.venue, marketType: sc.marketType, capabilities: sc.capabilities,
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

  // Keep screen target symbols resolved for saved screens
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
    if (mode !== "history") return;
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
  }, [ctx, mode, capsTargetKey, activeSymbolList, activeMarketCapKey, startDate]);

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

  const requestSig = `${targetSig}|${chosenDownloadKey}|${priceBasis}|${startDate}|${endDate}|${includeDelisted ? 1 : 0}`;

  const buildBaseRequest = useCallback((overrideKinds?: FetchKind[], overrideSymbols?: string[]): FetchInput | null => {
    const rawKinds = overrideKinds ?? applyPriceBasisToKinds(chosenDownload.map(k => k.fetchKind), priceBasis, showPriceBasis);
    if (rawKinds.length === 0) return null;
    const data = listOf<NonNullable<FetchInput["data"]>>(rawKinds, 1, 20);
    const todayStr = dateDaysAgo(0);
    const effectiveEnd = endDate && endDate !== todayStr ? endDate : null;
    const req: Record<string, unknown> = { data, start: startDate || null, end: effectiveEnd };
    if (overrideSymbols) {
      if (overrideSymbols.length === 0) return null;
      req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(overrideSymbols, 1, 10000);
      return req as FetchInput;
    }
    if (targetTab === "symbols") {
      if (pickedSymbols.length === 0) return null;
      req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(pickedSymbols.map(s => s.instrumentId), 1, 10000);
    } else if (pickedList?.kind === "index" && pickedList.indexSymbol) {
      req.index = { symbol: pickedList.indexSymbol };
    } else if (pickedList?.kind === "market") {
      req.market = pickedList.id;
      if (includeDelisted && canIncludeDelisted) req.includeInactive = true;
    } else if (pickedList?.kind === "screen" && resolvedScreenSymbols && resolvedScreenSymbols.length) {
      req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(resolvedScreenSymbols, 1, 10000);
    } else if (pickedList?.symbols && pickedList.symbols.length) {
      req.symbols = listOf<NonNullable<FetchInput["symbols"]>>(pickedList.symbols, 1, 10000);
    } else {
      return null;
    }
    return req as FetchInput;
  }, [chosenDownload, priceBasis, showPriceBasis, startDate, endDate, targetTab, pickedSymbols, pickedList, includeDelisted, canIncludeDelisted, resolvedScreenSymbols]);

  // Live backend estimate via market.estimate_fetch with strict reqId guard and date-range check.
  useEffect(() => {
    if (mode !== "history" || chosenDownload.length === 0 || !dateRangeValid) {
      estReqIdRef.current += 1;
      setEstimate(null);
      setEstimateSig("");
      setEstimateError(null);
      setEstimating(false);
      return;
    }
    const baseReq = buildBaseRequest();
    if (!baseReq) {
      estReqIdRef.current += 1;
      setEstimate(null);
      setEstimateSig("");
      setEstimateError(null);
      setEstimating(false);
      return;
    }
    const seq = ++estReqIdRef.current;
    const sigAtStart = requestSig;
    setEstimating(true);
    setEstimateError(null);
    const timer = window.setTimeout(() => {
      void createClient(ctx).estimate_fetch(baseReq as ContractTypes["estimate_fetch"]["input"]).then(res => {
        if (estReqIdRef.current !== seq) return;
        setEstimate(res);
        setEstimateSig(sigAtStart);
        setEstimateError(null);
        setEstimating(false);
      }).catch(err => {
        if (estReqIdRef.current !== seq) return;
        setEstimate(null);
        setEstimateSig("");
        setEstimateError(errorText(err));
        setEstimating(false);
      });
    }, 220);
    return () => { window.clearTimeout(timer); };
  }, [ctx, mode, chosenDownload.length, dateRangeValid, buildBaseRequest, requestSig]);

  const estimateWarnings = estimate?.failures ?? [];

  const hasValidHistoryTarget = targetTab === "symbols"
    ? pickedSymbols.length > 0
    : pickedList?.kind === "screen"
      ? (!resolvingScreen && Boolean(resolvedScreenSymbols && resolvedScreenSymbols.length > 0))
      : Boolean(pickedList);
  const canStartHistory = hasValidHistoryTarget && chosenDownload.length > 0 && dateRangeValid && !busy;

  // Never mutate startDate when toggling trades!
  const toggleDownloadKind = (kindId: string, next: boolean) => {
    setSelectedKinds(prev => ({ ...prev, [kindId]: next }));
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

  const executeFetchBatches = async (freeBatches: FetchInput[], paidBatches: FetchInput[]) => {
    setBusy(true);
    setProblem(null);
    knownDoneJobsRef.current = new Set(jobs.filter(j => j.state === "completed").map(j => j.jobId));
    try {
      const client = createClient(ctx);
      for (const batch of freeBatches) {
        await client.fetch({ ...batch, billing: "free" } as FetchInput);
      }
      for (const batch of paidBatches) {
        await client.fetch({ ...batch, billing: "paid" } as FetchInput);
      }
      setDownloadSubmitted(true);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const startDownload = async () => {
    if (!canStartHistory) return;
    setBusy(true);
    setProblem(null);
    try {
      const rawKinds = applyPriceBasisToKinds(chosenDownload.map(k => k.fetchKind), priceBasis, showPriceBasis);
      let batches: FetchInput[] = [];

      // Scheme A crosstalk-free batch splitting for symbol lists (Symbols tab, Watchlists, Saved Screens).
      if (activeSymbolList && activeSymbolList.length > 0) {
        const splitRes = await panelCall<{ batches: { symbols: string[]; data: FetchKind[] }[] }>(
          ctx,
          "split_fetch",
          { symbols: activeSymbolList, data: rawKinds },
        );
        for (const b of splitRes.batches ?? []) {
          const built = buildBaseRequest(b.data, b.symbols);
          if (built) batches.push(built);
        }
        if (batches.length === 0) {
          setProblem(t("No selected instruments support the chosen data kinds"));
          return;
        }
      } else {
        const single = buildBaseRequest(rawKinds);
        if (!single) {
          setProblem(t("No instruments match this screen"));
          return;
        }
        batches = [single];
      }

      // Partition free vs usage-billed kinds before estimation so free kinds never run under billing="paid".
      const candidateBatches = splitBatchKindsByBilling(batches, chosenDownload);
      const anyUsageBilled = chosenDownload.some(k => k.usageBilled);
      const freeBatches: FetchInput[] = [];
      const paidBatches: FetchInput[] = [];
      let paidCost: number | null = null;
      let paidBytes = 0;
      let paidSecs: number | null = null;
      const client = createClient(ctx);

      if (candidateBatches.length === 1 && estimate && estimateSig === requestSig && !estimating && !anyUsageBilled) {
        if (estimate.paidRequired) {
          paidBatches.push(candidateBatches[0]!);
          paidBytes = estimate.estimatedBytes;
          paidSecs = estimate.estimatedSeconds ?? null;
          paidCost = estimate.estimatedCostUsd ?? null;
        } else {
          freeBatches.push(candidateBatches[0]!);
        }
      } else {
        for (const b of candidateBatches) {
          const est = await client.estimate_fetch(b as ContractTypes["estimate_fetch"]["input"]);
          if (est.paidRequired) {
            paidBatches.push(b);
            paidBytes += est.estimatedBytes;
            if (est.estimatedSeconds != null) paidSecs = (paidSecs ?? 0) + est.estimatedSeconds;
            if (est.estimatedCostUsd != null) paidCost = (paidCost ?? 0) + est.estimatedCostUsd;
          } else {
            freeBatches.push(b);
          }
        }
      }

      if (paidBatches.length > 0) {
        setPaidConfirm({
          freeBatches,
          paidBatches,
          estimatedCostUsd: paidCost,
          estimatedBytes: paidBytes,
          estimatedSeconds: paidSecs,
          paidSources: collectPaidSources(chosenDownload),
        });
        return;
      }

      await executeFetchBatches(freeBatches, []);
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const controlJob = async (op: "cancel" | "resume" | "retry_failed", jobId: string) => {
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
  const basisScopeLabel = activeHistoryCaps.priceBasisLabels?.[priceBasis];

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
                  {renderListGroup(t("Markets"), allGroups.equityItems)}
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
              {canIncludeDelisted && <div className="mkb-dp-delisted">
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
              {capabilityGroups.length > 0 ? (
                <div className="mkb-dp-groups">
                  {capabilityGroups.map(group => (
                    <div key={group.id} className="mkb-dp-group">
                      <div className="mkb-dp-group-head">
                        <span className="mkb-dp-group-title">
                          {group.label}
                          {group.id === "bars" && showPriceBasis && basisScopeLabel && (
                            <span className="mkb-dp-kind-note">{t("Only applies to {scope}", { scope: basisScopeLabel })}</span>
                          )}
                        </span>
                        {group.id === "bars" && showPriceBasis && (
                          <TxSegmented
                            size="sm"
                            label={t("Price basis")}
                            value={priceBasis}
                            onChange={next => setPriceBasis(next as PriceBasisOption)}
                            options={priceBasisChoices.map(b => ({ value: b, label: basisLabel(b) || b }))}
                          />
                        )}
                      </div>
                      <div className="mkb-dp-kind-list">
                        {group.items.map(k => {
                          const coveredBy = group.id === "bars" ? checkedCoveringTf(k, group.items, selectedKinds) : null;
                          return (
                            <label
                              key={k.id}
                              className="mkb-dp-kind-row"
                              title={[
                                k.label,
                                k.scopeLabel ? t("Only applies to {scope}", { scope: k.scopeLabel }) : "",
                                coveredBy ? t("Covered by {tf}", { tf: coveredBy }) : "",
                                k.sourceName,
                                k.depthLabel,
                              ].filter(Boolean).join(" · ")}
                            >
                              <TxCheckbox checked={Boolean(selectedKinds[k.id])} name={k.label}
                                onCheckedChange={next => toggleDownloadKind(k.id, next)} />
                              <span className="n">
                                <span>{k.label}</span>
                                {coveredBy && <span className="mkb-dp-kind-note">{t("Covered by {tf}", { tf: coveredBy })}</span>}
                                {k.scopeLabel && <span className="mkb-dp-kind-note">{t("Only applies to {scope}", { scope: k.scopeLabel })}</span>}
                              </span>
                              <span className="s">{k.sourceName}</span>
                              <span className="h mkb-num">{k.depthLabel}</span>
                            </label>
                          );
                        })}
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <TxEmpty title={targetTab === "symbols" && pickedSymbols.length === 0 ? t("Pick one or more symbols") : t("No enabled source covers it")} />
              )}
            </div>

            <div className="mkb-dp-section">
              <div className="mkb-h"><h3>{t("Date range")}</h3></div>
              <div className="mkb-dp-range-wrap">
                <div className="mkb-dp-presets">
                  {datePresets.map(p => {
                    const todayStr = dateDaysAgo(0);
                    return (
                      <TxButton
                        key={p.id}
                        size="sm"
                        variant={(!endDate || endDate === todayStr) && startDate === p.value ? "default" : "quiet"}
                        onClick={() => { setStartDate(p.value); setEndDate(todayStr); }}
                      >
                        <span>{p.label}</span>
                      </TxButton>
                    );
                  })}
                </div>
                <div className="mkb-dp-period-row">
                  <TxInput type="date" className="mkb-num" value={startDate} onChange={e => setStartDate(e.target.value)}
                    aria-label={t("From")} />
                  <span>→</span>
                  <TxInput type="date" className="mkb-num" value={endDate} onChange={e => setEndDate(e.target.value)}
                    aria-label={t("To")} />
                </div>
              </div>
              {!dateRangeValid && (
                <div className="mkb-fail"><span className="mkb-fixing">{t("Start date must be on or before end date")}</span></div>
              )}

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
                        {task.state === "interrupted" && (
                          <TxButton size="sm" variant="quiet" onClick={() => void controlJob("resume", task.id)}><span>{t("Resume")}</span></TxButton>
                        )}
                        {(task.canRetry ?? (task.failed ?? 0) > 0) && task.state !== "running" && task.state !== "waiting" && (
                          <TxButton size="sm" variant="quiet" onClick={() => void controlJob("retry_failed", task.id)}><span>{t("Retry failed")}</span></TxButton>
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
                      {task.failures && task.failures.length > 0 && (
                        <div className="mkb-dp-job-fails">
                          {task.failures.slice(0, 3).map((f, idx) => (
                            <span key={`${f.target}-${f.kind}-${idx}`} className="mkb-dp-job-fail-line">
                              {f.target} · {f.kind}: {f.problem?.message || f.problem?.code || t("Failed")}
                            </span>
                          ))}
                        </div>
                      )}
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

    <TxDialog
      open={Boolean(paidConfirm)}
      onOpenChange={next => { if (!next) setPaidConfirm(null); }}
      title={t("Confirm usage-billed download")}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => setPaidConfirm(null)}><span>{t("Cancel")}</span></TxButton>
        <TxButton size="sm" variant="primary" loading={busy} disabled={busy} onClick={() => {
          const pending = paidConfirm;
          setPaidConfirm(null);
          if (pending) void executeFetchBatches(pending.freeBatches, pending.paidBatches);
        }}><span>{t("Confirm download")}</span></TxButton>
      </>}
    >
      {paidConfirm && (
        <div className="mkb-dp-confirm-body">
          <p className="mkb-w-confirm">
            {t("This download uses a usage-billed data source and will incur charges on your provider account.")}
          </p>
          <div className="mkb-dp-est-card">
            {paidConfirm.paidSources.length > 0 && (
              <div className="mkb-dp-est-row">
                <span>{t("Source")}</span>
                <span>{paidConfirm.paidSources.join(", ")}</span>
              </div>
            )}
            <div className="mkb-dp-est-row">
              <span>{t("Estimated cost")}</span>
              <span className="mkb-num">
                {paidConfirm.estimatedCostUsd != null ? `$${paidConfirm.estimatedCostUsd.toFixed(2)}` : t("Metered by source")}
              </span>
            </div>
            <div className="mkb-dp-est-row">
              <span>{t("Estimated size")}</span>
              <span className="mkb-num">{formatBytes(paidConfirm.estimatedBytes)}</span>
            </div>
            {paidConfirm.estimatedSeconds != null && (
              <div className="mkb-dp-est-row">
                <span>{t("Estimated time")}</span>
                <span className="mkb-num">{formatDuration(paidConfirm.estimatedSeconds)}</span>
              </div>
            )}
          </div>
        </div>
      )}
    </TxDialog>
  </div>;
}
