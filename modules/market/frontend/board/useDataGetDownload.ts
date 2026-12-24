/* Market Data panel · Get data tab · Download orchestration hook: race-safe live estimation,
   per-kind depth-conflict routing, free vs usage-billed batch splitting, paid confirmation handoff,
   and inline download task progress / cancellation control. */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import {
  dateOfNs,
  errorText,
  listOf,
  panelCall,
  tasksOf,
  type FetchInput,
  type FetchKind,
  type JobRow,
  type Task,
} from "../panel/data";
import {
  applyPriceBasisToKinds,
  collectPaidSources,
  controlDownloadJob,
  coverageMatchesMarketOrVenue,
  dateDaysAgo,
  eligibleSourcesForTarget,
  parseDepthConflicts,
  splitBatchKindsByBilling,
  type DepthConflict,
  type DepthConflictOption,
  type DownloadCapability,
  type GetMode,
  type InitialDownloadSymbol,
  type LiveSourceRow,
  type PickedList,
  type PriceBasisOption,
  type TargetTab,
} from "./dataPanelShared";

export type PitModeOption = "strict" | "statutory_lag";

export interface PitPartitionedKinds {
  kinds: FetchKind[];
  pitMode: PitModeOption | undefined;
}

type AutoKindPitResolution = "strict" | "statutory_lag" | "none" | "uncovered";

export function hasFundamentalsPitKind(kinds: ReadonlyArray<FetchKind>): boolean {
  return kinds.some(k => {
    const name = typeof k === "string" ? k : k.kind;
    return name === "financials" || name === "shares";
  });
}

function isUsableSourceRow(src: LiveSourceRow): boolean {
  if (src.role === "disabled" || !src.enabled) return false;
  if (src.credentials === "required" && !src.keyConfigured) return false;
  if (src.state === "unsubscribed" || src.state === "key_rejected") return false;
  return true;
}

function resolveAutoKindPitMode(
  usableSources: ReadonlyArray<LiveSourceRow>,
  kindName: "financials" | "shares",
  scopeHints: ReadonlyArray<string>,
): AutoKindPitResolution {
  const kindCovs = usableSources.flatMap(s => s.coverage.filter(c => c.kind === kindName));
  if (kindCovs.length === 0) return "uncovered";

  const concreteScopes = [...new Set(
    scopeHints
      .map(s => s.trim().toUpperCase())
      .filter(s => s && s !== "MIXED"),
  )];

  const marketsToCheck = concreteScopes.length > 0
    ? concreteScopes
    : [...new Set(kindCovs.flatMap(c => (c.scope.markets ?? []).map(m => m.trim().toUpperCase())).filter(Boolean))];

  const marketTiers: ("strict" | "statutory_lag" | "none")[] = [];
  if (marketsToCheck.length > 0) {
    for (const mkt of marketsToCheck) {
      const mktCovs = kindCovs.filter(c => coverageMatchesMarketOrVenue(c, mkt));
      if (mktCovs.length === 0) continue;
      if (mktCovs.some(c => c.pointInTime)) marketTiers.push("strict");
      else if (mktCovs.some(c => c.statutoryLag)) marketTiers.push("statutory_lag");
      else marketTiers.push("none");
    }
  } else {
    if (kindCovs.some(c => c.pointInTime)) marketTiers.push("strict");
    else if (kindCovs.some(c => c.statutoryLag)) marketTiers.push("statutory_lag");
    else marketTiers.push("none");
  }

  if (marketTiers.length === 0) return "uncovered";
  if (marketTiers.some(tier => tier === "none")) return "none";
  if (marketTiers.some(tier => tier === "statutory_lag")) return "statutory_lag";
  return "strict";
}

export function resolveFundamentalsPitMode(
  sources: ReadonlyArray<LiveSourceRow>,
  sourceId: string,
  kinds: ReadonlyArray<FetchKind>,
  scopeHints: ReadonlyArray<string> = [],
): PitModeOption | undefined {
  if (!hasFundamentalsPitKind(kinds)) return undefined;
  const fundKinds = kinds.filter(k => {
    const name = typeof k === "string" ? k : k.kind;
    return name === "financials" || name === "shares";
  });
  const fundKindNames = new Set(fundKinds.map(k => (typeof k === "string" ? k : k.kind)));
  if (sourceId) {
    const src = sources.find(s => s.source.sourceId === sourceId);
    const matchingCovs = (src?.coverage ?? []).filter(c => fundKindNames.has(c.kind));
    if (matchingCovs.some(c => c.pointInTime)) return "strict";
    if (matchingCovs.some(c => c.statutoryLag)) return "statutory_lag";
    return fundKindNames.has("financials") ? "strict" : undefined;
  }
  // Auto mode: evaluate per-market availability so mixed scopes never force strict PIT on markets
  // that only have statutoryLag financials (e.g. Eastmoney-only CN) or non-PIT shares (e.g. HK Yahoo).
  const usable = sources.filter(isUsableSourceRow);
  const hasFin = fundKindNames.has("financials");
  const hasShares = fundKindNames.has("shares");
  const finRes: AutoKindPitResolution = hasFin ? resolveAutoKindPitMode(usable, "financials", scopeHints) : "uncovered";
  const shRes: AutoKindPitResolution = hasShares ? resolveAutoKindPitMode(usable, "shares", scopeHints) : "uncovered";

  if (hasFin && !hasShares) {
    if (finRes === "statutory_lag") return "statutory_lag";
    return "strict";
  }
  if (hasShares && !hasFin) {
    if (shRes === "none") return undefined;
    if (shRes === "statutory_lag") return "statutory_lag";
    return "strict";
  }
  // Both financials and shares selected: if no target market has usable financials (e.g. HK),
  // follow shares availability so HK shares is not blocked by pitMode="strict".
  if (finRes === "uncovered") {
    if (shRes === "none") return undefined;
    if (shRes === "statutory_lag") return "statutory_lag";
    return "strict";
  }
  if (finRes === "statutory_lag") return "statutory_lag";
  return "strict";
}

/**
 * In Auto mode, split `shares` into its own request batch when co-selected with `financials` and
 * their resolved `pitMode` differs (e.g. US+HK where US financials uses `strict` while US+HK
 * shares omits `pitMode` so backend picks SEC for US and Yahoo for HK).
 */
export function partitionKindsByPitMode(
  sources: ReadonlyArray<LiveSourceRow>,
  sourceId: string,
  kinds: ReadonlyArray<FetchKind>,
  scopeHints: ReadonlyArray<string> = [],
): PitPartitionedKinds[] {
  if (kinds.length === 0) return [];
  const kindNameOf = (k: FetchKind) => (typeof k === "string" ? k : k.kind);
  const hasFin = kinds.some(k => kindNameOf(k) === "financials");
  const hasShares = kinds.some(k => kindNameOf(k) === "shares");
  if (!sourceId && hasFin && hasShares) {
    const usable = sources.filter(isUsableSourceRow);
    const finRes = resolveAutoKindPitMode(usable, "financials", scopeHints);
    const shRes = resolveAutoKindPitMode(usable, "shares", scopeHints);
    if (finRes !== "uncovered" && shRes !== "uncovered") {
      const nonShares = kinds.filter(k => kindNameOf(k) !== "shares");
      const sharesOnly = kinds.filter(k => kindNameOf(k) === "shares");
      const finPit = resolveFundamentalsPitMode(sources, "", nonShares, scopeHints);
      const shPit = resolveFundamentalsPitMode(sources, "", sharesOnly, scopeHints);
      if (finPit !== shPit) {
        return [
          { kinds: nonShares, pitMode: finPit },
          { kinds: sharesOnly, pitMode: shPit },
        ];
      }
    }
  }
  return [{ kinds: [...kinds], pitMode: resolveFundamentalsPitMode(sources, sourceId, kinds, scopeHints) }];
}

export function conflictKeyOf(kind: string, timeframe?: string | null): string {
  return `${kind}:${timeframe ?? ""}`;
}

export function groupKindsBySource(
  rawKinds: readonly FetchKind[],
  conflictOverrides: Readonly<Record<string, string>>,
  sourceOverride: string,
): Map<string, FetchKind[]> {
  const bySource = new Map<string, FetchKind[]>();
  for (const k of rawKinds) {
    const scopedSrc = conflictOverrides[conflictKeyOf(k.kind, k.timeframe)] ?? sourceOverride;
    const bucket = bySource.get(scopedSrc) ?? [];
    bucket.push(k);
    bySource.set(scopedSrc, bucket);
  }
  return bySource;
}

export function mergeEstimateResults(
  results: readonly ContractTypes["estimate_fetch"]["output"][],
): ContractTypes["estimate_fetch"]["output"] {
  const first = results[0]!;
  if (results.length === 1) return first;
  const paidSources = [...new Set(results.flatMap(r => r.paidSources ?? []))];
  return {
    ...first,
    items: results.reduce((sum, r) => sum + (r.items ?? 0), 0),
    estimatedBytes: results.reduce((sum, r) => sum + (r.estimatedBytes ?? 0), 0),
    estimatedDownloadBytes: results.reduce((sum, r) => sum + (r.estimatedDownloadBytes ?? r.estimatedBytes ?? 0), 0),
    estimatedSeconds: results.reduce((sum, r) => sum + (r.estimatedSeconds ?? 0), 0),
    paidRequired: results.some(r => r.paidRequired),
    paidSources,
    estimatedCostUsd: null,
    failures: results.flatMap(r => r.failures ?? []),
    conflicts: results.flatMap(r => r.conflicts ?? []),
  };
}

export interface BuildHistoryFetchRequestParams {
  kinds: readonly FetchKind[];
  startDate: string;
  endDate: string;
  todayStr?: string;
  source: string;
  pitMode?: PitModeOption | null;
  targetTab: TargetTab;
  pickedSymbols: readonly InitialDownloadSymbol[];
  pickedList: PickedList | null;
  includeDelisted: boolean;
  canIncludeDelisted: boolean;
  resolvedScreenSymbols: readonly string[] | null;
  overrideSymbols?: readonly string[];
}

export function buildHistoryFetchRequest(params: BuildHistoryFetchRequestParams): FetchInput | null {
  const {
    kinds,
    startDate,
    endDate,
    todayStr = dateDaysAgo(0),
    source,
    pitMode,
    targetTab,
    pickedSymbols,
    pickedList,
    includeDelisted,
    canIncludeDelisted,
    resolvedScreenSymbols,
    overrideSymbols,
  } = params;
  if (kinds.length === 0) return null;
  const data = listOf<NonNullable<FetchInput["data"]>>([...kinds], 1, 20);
  const effectiveEnd = endDate && endDate !== todayStr ? endDate : null;
  const req: Record<string, unknown> = {
    data,
    start: startDate || null,
    end: effectiveEnd,
    ...(source ? { source } : {}),
    ...(pitMode ? { pitMode } : {}),
  };
  if (overrideSymbols) {
    if (overrideSymbols.length === 0) return null;
    req.symbols = listOf<NonNullable<FetchInput["symbols"]>>([...overrideSymbols], 1, 10000);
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
    req.symbols = listOf<NonNullable<FetchInput["symbols"]>>([...resolvedScreenSymbols], 1, 10000);
  } else if (pickedList?.symbols && pickedList.symbols.length) {
    req.symbols = listOf<NonNullable<FetchInput["symbols"]>>([...pickedList.symbols], 1, 10000);
  } else {
    return null;
  }
  return req as FetchInput;
}

export function selectInlineDownloadTasks(
  jobs: readonly JobRow[],
  downloadSubmitted: boolean,
  knownDoneJobIds: ReadonlySet<string>,
): Task[] {
  const finished = new Set<string>();
  if (downloadSubmitted) {
    for (const j of jobs) {
      if (j.state === "completed" && !knownDoneJobIds.has(j.jobId)) {
        finished.add(j.jobId);
      }
    }
  }
  return tasksOf([...jobs], finished).filter(task => task.state !== "cancelled");
}

export interface UseDataGetDownloadParams {
  ctx: ModuleContext;
  active: boolean;
  mode: GetMode;
  sources: readonly LiveSourceRow[];
  jobs: readonly JobRow[];
  targetTab: TargetTab;
  targetSig: string;
  pickedSymbols: readonly InitialDownloadSymbol[];
  pickedList: PickedList | null;
  resolvedScreenSymbols: readonly string[] | null;
  resolvingScreen: boolean;
  activeSymbolList: readonly string[] | null;
  chosenDownload: readonly DownloadCapability[];
  chosenDownloadKey: string;
  priceBasis: PriceBasisOption;
  showPriceBasis: boolean;
  includeDelisted: boolean;
  canIncludeDelisted: boolean;
  startDate: string;
  endDate: string;
  dateRangeValid: boolean;
  onApplyTrimStart: (nextDay: string) => void;
  onRefresh: () => void;
}

export function useDataGetDownload({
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
  onApplyTrimStart,
  onRefresh,
}: UseDataGetDownloadParams) {
  const [sourceOverride, setSourceOverride] = useState<string>("");
  const [conflictOverrides, setConflictOverrides] = useState<Record<string, string>>({});
  const [estimate, setEstimate] = useState<ContractTypes["estimate_fetch"]["output"] | null>(null);
  const [estimateSig, setEstimateSig] = useState<string>("");
  const [estimateError, setEstimateError] = useState<string | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [downloadSubmitted, setDownloadSubmitted] = useState(false);
  const [fetchConfirmProps, setFetchConfirmProps] = useState<Record<string, unknown> | null>(null);
  const knownDoneJobsRef = useRef<Set<string>>(new Set());
  const estReqIdRef = useRef(0);

  const scopeHints = useMemo<string[]>(() => {
    if (targetTab === "symbols") {
      return [...new Set(pickedSymbols.map(s => s.venue || s.market.toUpperCase()).filter(Boolean))];
    }
    if (!pickedList) return [];
    const hints: string[] = [];
    if (pickedList.items && pickedList.items.length > 0) {
      for (const item of pickedList.items) {
        const v = item.venue?.trim();
        if (v) hints.push(v.toUpperCase());
      }
    }
    if (pickedList.venue) hints.push(pickedList.venue);
    if (pickedList.id.startsWith("crypto:")) hints.push(pickedList.id);
    if (pickedList.market && pickedList.market.toLowerCase() !== "mixed") {
      hints.push(pickedList.market.toUpperCase());
    } else if (hints.length === 0 && pickedList.market) {
      hints.push(pickedList.market.toUpperCase());
    }
    return [...new Set(hints)];
  }, [targetTab, pickedSymbols, pickedList]);

  const overrideSourceChoices = useMemo(
    () => eligibleSourcesForTarget(sources, scopeHints, chosenDownload.map(k => k.fetchKind)),
    [sources, scopeHints, chosenDownload],
  );

  useEffect(() => {
    if (sourceOverride && !overrideSourceChoices.some(s => s.source.sourceId === sourceOverride)) {
      setSourceOverride("");
    }
  }, [sourceOverride, overrideSourceChoices]);

  const conflictOverrideSig = useMemo(
    () => Object.entries(conflictOverrides).sort(([a], [b]) => a.localeCompare(b)).map(([k, v]) => `${k}=${v}`).join(","),
    [conflictOverrides],
  );

  // Clear scoped conflict overrides only when target changes or user explicitly picks a global sourceOverride.
  useEffect(() => {
    setConflictOverrides(prev => (Object.keys(prev).length === 0 ? prev : {}));
  }, [targetSig, sourceOverride]);

  const requestSig = `${targetSig}|${chosenDownloadKey}|${priceBasis}|${startDate}|${endDate}|${includeDelisted ? 1 : 0}|${sourceOverride}|${conflictOverrideSig}`;

  const buildBaseRequest = useCallback((
    overrideKinds?: FetchKind[],
    overrideSymbols?: string[],
    explicitSource?: string | null,
    explicitPitMode?: PitModeOption | null,
  ): FetchInput | null => {
    const rawKinds = overrideKinds ?? applyPriceBasisToKinds(chosenDownload.map(k => k.fetchKind), priceBasis, showPriceBasis);
    const resolvedSource = explicitSource !== undefined ? (explicitSource || "") : sourceOverride;
    const pitMode = explicitPitMode !== undefined
      ? explicitPitMode
      : resolveFundamentalsPitMode(sources, resolvedSource, rawKinds, scopeHints);
    return buildHistoryFetchRequest({
      kinds: rawKinds,
      startDate,
      endDate,
      source: resolvedSource,
      pitMode,
      targetTab,
      pickedSymbols,
      pickedList,
      includeDelisted,
      canIncludeDelisted,
      resolvedScreenSymbols,
      overrideSymbols,
    });
  }, [
    chosenDownload,
    priceBasis,
    showPriceBasis,
    sources,
    scopeHints,
    startDate,
    endDate,
    sourceOverride,
    targetTab,
    pickedSymbols,
    pickedList,
    includeDelisted,
    canIncludeDelisted,
    resolvedScreenSymbols,
  ]);

  // Live backend estimate via market.estimate_fetch with strict reqId guard, date-range check, and includeCost=false
  // so interactive checkbox/date changes never fire live usage-billed metadata.get_cost API requests.
  useEffect(() => {
    if (!active) return;
    if (mode !== "history" || chosenDownload.length === 0 || !dateRangeValid) {
      estReqIdRef.current += 1;
      setEstimate(null);
      setEstimateSig("");
      setEstimateError(null);
      setEstimating(false);
      return;
    }
    const rawKinds = applyPriceBasisToKinds(chosenDownload.map(k => k.fetchKind), priceBasis, showPriceBasis);
    const bySource = groupKindsBySource(rawKinds, conflictOverrides, sourceOverride);
    const estReqs: FetchInput[] = [];
    for (const [src, kinds] of bySource.entries()) {
      for (const part of partitionKindsByPitMode(sources, src, kinds, scopeHints)) {
        const built = buildBaseRequest(part.kinds, undefined, src || null, part.pitMode ?? null);
        if (built) estReqs.push(built);
      }
    }
    if (estReqs.length === 0) {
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
      const client = createClient(ctx);
      void Promise.all(
        estReqs.map(req => client.estimate_fetch({ ...req, includeCost: false } as ContractTypes["estimate_fetch"]["input"])),
      ).then(results => {
        if (estReqIdRef.current !== seq) return;
        setEstimate(mergeEstimateResults(results));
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
    return () => {
      window.clearTimeout(timer);
      estReqIdRef.current += 1;
    };
  }, [active, ctx, mode, chosenDownload, priceBasis, showPriceBasis, dateRangeValid, buildBaseRequest, requestSig, conflictOverrides, sourceOverride, sources, scopeHints]);

  const estimateWarnings = estimate?.failures ?? [];
  const depthConflicts = useMemo<DepthConflict[]>(() => parseDepthConflicts(estimate?.conflicts), [estimate?.conflicts]);

  const applyDepthConflictOption = (conflict: DepthConflict, opt: DepthConflictOption) => {
    if (opt.id === "keep_preferred_trim_start") {
      const nextDay = dateOfNs(opt.start);
      if (nextDay) onApplyTrimStart(nextDay);
      return;
    }
    if (opt.id === "use_deeper_free" && opt.sourceId) {
      // Scope override strictly to this conflicting kind/timeframe so co-selected kinds (e.g. actions/financials)
      // keep their own routing and mixed watchlists never auto-reset this choice.
      setConflictOverrides(prev => ({
        ...prev,
        [conflictKeyOf(conflict.kind, conflict.timeframe)]: opt.sourceId,
      }));
    }
  };

  const hasValidHistoryTarget = targetTab === "symbols"
    ? pickedSymbols.length > 0
    : pickedList?.kind === "screen"
      ? (!resolvingScreen && Boolean(resolvedScreenSymbols && resolvedScreenSymbols.length > 0))
      : Boolean(pickedList);
  const canStartHistory = hasValidHistoryTarget && chosenDownload.length > 0 && dateRangeValid && !busy;

  const executeFreeBatches = async (freeBatches: FetchInput[]) => {
    setBusy(true);
    setProblem(null);
    knownDoneJobsRef.current = new Set(jobs.filter(j => j.state === "completed").map(j => j.jobId));
    try {
      const client = createClient(ctx);
      for (const batch of freeBatches) {
        await client.fetch({ ...batch, billing: "free" } as FetchInput);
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
      const todayStr = dateDaysAgo(0);
      const effectiveEnd = endDate && endDate !== todayStr ? endDate : null;
      const kindsBySource = groupKindsBySource(rawKinds, conflictOverrides, sourceOverride);

      const candidateBatches: { req: FetchInput; knownBilling?: "free" | "paid" }[] = [];

      // Backend `split_fetch` partitions mixed symbols by compatibility and exact free vs usage-billed tier at start/source.
      if (activeSymbolList && activeSymbolList.length > 0) {
        for (const [scopedSrc, scopedKinds] of kindsBySource.entries()) {
          for (const part of partitionKindsByPitMode(sources, scopedSrc, scopedKinds, scopeHints)) {
            const splitRes = await panelCall<{ batches: { symbols: string[]; data: FetchKind[]; billing?: "free" | "paid" }[] }>(
              ctx,
              "split_fetch",
              {
                symbols: activeSymbolList,
                data: part.kinds,
                start: startDate || null,
                end: effectiveEnd,
                ...(scopedSrc ? { source: scopedSrc } : {}),
              },
            );
            for (const b of splitRes.batches ?? []) {
              const built = buildBaseRequest(b.data, b.symbols, scopedSrc || null, part.pitMode ?? null);
              if (built) candidateBatches.push({ req: built, knownBilling: b.billing });
            }
          }
        }
        if (candidateBatches.length === 0) {
          setProblem(t("No selected instruments support the chosen data kinds"));
          return;
        }
      } else {
        for (const [scopedSrc, scopedKinds] of kindsBySource.entries()) {
          for (const part of partitionKindsByPitMode(sources, scopedSrc, scopedKinds, scopeHints)) {
            const single = buildBaseRequest(part.kinds, undefined, scopedSrc || null, part.pitMode ?? null);
            if (!single) continue;
            const split = splitBatchKindsByBilling([single], chosenDownload);
            for (const b of split) candidateBatches.push({ req: b });
          }
        }
        if (candidateBatches.length === 0) {
          setProblem(t("No instruments match this screen"));
          return;
        }
      }

      const freeBatches: FetchInput[] = [];
      const paidBatches: FetchInput[] = [];
      const paidSourceNames = new Set<string>(collectPaidSources(chosenDownload));
      const client = createClient(ctx);
      const sourceLabelById = new Map(sources.map(s => [s.source.sourceId, t(s.source.name)]));
      const addPaidSource = (id: string) => {
        if (id) paidSourceNames.add(sourceLabelById.get(id) ?? id);
      };

      const canReuseLiveEstimate = candidateBatches.length === 1 && estimate && estimateSig === requestSig && !estimating;
      if (canReuseLiveEstimate) {
        if (estimate.paidRequired) {
          paidBatches.push(candidateBatches[0]!.req);
          for (const s of estimate.paidSources ?? []) addPaidSource(s);
        } else {
          freeBatches.push(candidateBatches[0]!.req);
        }
      } else {
        for (const entry of candidateBatches) {
          if (entry.knownBilling === "free") {
            freeBatches.push(entry.req);
            continue;
          }
          const est = await client.estimate_fetch({
            ...entry.req,
            includeCost: false,
          } as ContractTypes["estimate_fetch"]["input"]);
          if (est.paidRequired) {
            paidBatches.push(entry.req);
            for (const s of est.paidSources ?? []) addPaidSource(s);
          } else {
            freeBatches.push(entry.req);
          }
        }
      }

      if (paidBatches.length > 0) {
        knownDoneJobsRef.current = new Set(jobs.filter(j => j.state === "completed").map(j => j.jobId));
        setFetchConfirmProps({
          requests: paidBatches as unknown as Record<string, unknown>[],
          ...(freeBatches.length > 0 ? { freeRequests: freeBatches as unknown as Record<string, unknown>[] } : {}),
          paidSources: [...paidSourceNames],
        });
        return;
      }

      await executeFreeBatches(freeBatches);
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const jobById = useMemo(() => new Map(jobs.map(j => [j.jobId, j])), [jobs]);

  const controlJob = async (op: "cancel" | "resume" | "retry_failed", jobId: string, billing?: "free" | "paid") => {
    setProblem(null);
    try {
      const done = await controlDownloadJob(ctx, op, jobId, jobById.get(jobId), billing, setFetchConfirmProps);
      if (done) onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const inlineDownloadTasks = useMemo(
    () => selectInlineDownloadTasks(jobs, downloadSubmitted, knownDoneJobsRef.current),
    [jobs, downloadSubmitted],
  );

  const confirmHandlers = {
    completed: () => {
      setFetchConfirmProps(null);
      setDownloadSubmitted(true);
      onRefresh();
    },
    cancelled: () => setFetchConfirmProps(null),
    failed: (payload: unknown) => {
      const msg = payload && typeof payload === "object" && "message" in payload
        ? String((payload as { message?: unknown }).message) : null;
      if (msg) setProblem(msg);
    },
  };

  return {
    scopeHints,
    sourceOverride,
    setSourceOverride,
    overrideSourceChoices,
    estimate,
    estimating,
    estimateError,
    estimateWarnings,
    depthConflicts,
    applyDepthConflictOption,
    busy,
    problem,
    setProblem,
    canStartHistory,
    startDownload,
    controlJob,
    inlineDownloadTasks,
    downloadSubmitted,
    fetchConfirmProps,
    confirmHandlers,
  };
}
