/* Live Screener coordinator: implements User Rule 1 (in-place save, Save As, preset save-as-new,
   catalog-refresh edit protection, zero-flash debounce, abortable missing-history fetch, backend header sorting,
   and cancellable / cleanly switchable Formula & Script modes). */
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { ModuleContextProvider, Platform, type Json } from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, marketCall, panelCall, type SourceRow } from "../panel/data";
import "./dataPanel.css";
import { Detail, openInstrumentInChart } from "./Detail";
import type { Keys, ScreenList, ScreenMode } from "./nav";
import { useContainerWidth } from "./polling";
import { nextSort, type Sort } from "./QuoteTable";
import { ScreenerEditor, type MenuSectionItem } from "./ScreenerEditor";
import {
  abortableSleep, allowedCondFieldsForMarkets, baseScopes, buildScreenRequestPayload, buildWriteScreenOperation,
  canonicalScreenSymbol, COND_GROUPS, CRYPTO_SOURCE_IDS, DEFAULT_SCRIPT,
  inferMarketKindsFromInstruments, isAbortError, isPresetScreenId, isSavedScreenId,
  marketKindsOf, parseCondScalar, planScreenSaveAction, pruneScreenStateForMarkets,
  resolveSortForDefinition, scopeKeyOf, serializeConditions, shouldApplyCatalogDefinition, suggestCopyScreenName,
  toBoardInst,
  type CondRow, type MarketKind, type MissingHistory, type PresetDef, type SavedScreenSummary,
  type ScopeOption, type ScreenOutput, type ScreenRowObj,
} from "./screenerModel";
import { ScreenerResults } from "./ScreenerResults";
import { isEnabledSourceBroken } from "./sourceHealth";

export function Screener({ list, mode: initialMode, keys, selectedId, refreshSeq = 0, onDirtyChange }: {
  list: ScreenList;
  mode: ScreenMode;
  keys: Keys;
  selectedId?: string | null;
  refreshSeq?: number;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [presets, setPresets] = useState<PresetDef[]>([]);
  const [savedScreens, setSavedScreens] = useState<SavedScreenSummary[]>([]);
  const [sources, setSources] = useState<SourceRow[]>([]);
  const [retryingSources, setRetryingSources] = useState(false);
  const [activeId, setActiveId] = useState<string>(() => {
    if (selectedId) return selectedId;
    if (initialMode === "script") return "draft:script";
    if (list === "limit") return "preset:cn_limit_up";
    if (list === "yest") return "preset:cn_yesterday_limit_up";
    if (list === "margin") return "preset:cn_margin_net_buy";
    return "preset:cn_gainers";
  });
  const [savedRevision, setSavedRevision] = useState<number | null>(null);
  const awaitingInitialDef = Boolean(selectedId && selectedId !== "preset:cn_gainers");
  const [title, setTitle] = useState<string>(() => (
    awaitingInitialDef
      ? ""
      : initialMode === "script" && !selectedId
        ? t("New screen script")
        : t("A-shares gainers")
  ));
  const [mode, setMode] = useState<ScreenMode>(initialMode);
  const [marketScope, setMarketScope] = useState<string>(() => (awaitingInitialDef ? "" : "CN"));
  const [scopeObj, setScopeObj] = useState<Record<string, unknown>>({ kind: "market", market: "CN" });
  const [conditions, setConditions] = useState<CondRow[]>([{ field: "pct", op: ">", rhs: 0 }]);
  const [formula, setFormula] = useState<string>("pct > 0");
  const [script, setScript] = useState<string>(DEFAULT_SCRIPT);
  const [scriptPath, setScriptPath] = useState<string | null>(null);
  const [groupBy, setGroupBy] = useState<string | null>(null);
  const [columns, setColumns] = useState<string[] | null>(null);
  const [result, setResult] = useState<ScreenOutput | null>(null);
  const [running, setRunning] = useState(false);
  const [pendingRun, setPendingRun] = useState(!awaitingInitialDef && initialMode !== "script");
  const [hasRun, setHasRun] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedFeedback, setSavedFeedback] = useState<string | null>(null);
  const [saveDialog, setSaveDialog] = useState<{ open: boolean; title: string; name: string }>({
    open: false, title: "", name: "",
  });
  const [filling, setFilling] = useState(false);
  const [fillProgress, setFillProgress] = useState(0);
  const [problem, setProblem] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [migrationNotice, setMigrationNotice] = useState<string | null>(null);
  const [sort, setSort] = useState<Sort | null>({ key: "pct", dir: -1 });
  const [openRow, setOpenRow] = useState<ScreenRowObj | null>(null);
  const [menu, setMenu] = useState(false);
  const [menuQuery, setMenuQuery] = useState("");
  const [dynamicScopes, setDynamicScopes] = useState<ScopeOption[]>(() => baseScopes());

  const rootRef = useRef<HTMLDivElement>(null);
  const rootWidth = useContainerWidth(rootRef, 1280);
  const narrow = rootWidth <= 1149;
  const sideRef = useRef<HTMLDivElement>(null);
  const mountedRef = useRef(true);
  const runReqId = useRef(0);
  const runAbortRef = useRef<AbortController | null>(null);
  const fillAbortRef = useRef<AbortController | null>(null);
  const loadDefReqId = useRef(0);
  const appliedDefIdRef = useRef<string | null>(null);
  const dirtyRef = useRef(false);
  const onDirtyChangeRef = useRef(onDirtyChange);
  onDirtyChangeRef.current = onDirtyChange;
  const setDirty = useCallback((next: boolean) => {
    if (dirtyRef.current !== next) {
      dirtyRef.current = next;
      onDirtyChangeRef.current?.(next);
    } else {
      dirtyRef.current = next;
    }
  }, []);
  const autoFilledSig = useRef<string | null>(null);
  const savedTimerRef = useRef<number | null>(null);
  const sortRef = useRef<Sort | null>(sort);
  sortRef.current = sort;
  const pendingWatchlistCleanupRef = useRef<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      onDirtyChangeRef.current?.(false);
      runAbortRef.current?.abort();
      fillAbortRef.current?.abort();
      if (savedTimerRef.current != null) window.clearTimeout(savedTimerRef.current);
    };
  }, []);

  const lastSelectedIdRef = useRef<string | null | undefined>(selectedId);
  const lastRefreshSeqRef = useRef<number>(refreshSeq);
  const [reloadToken, setReloadToken] = useState(0);

  // React ONLY to external selectedId / refreshSeq prop changes (never overwrite local user edits like scope -> "custom").
  // Batching activeId + reloadToken prevents the definition-loader effect from firing with a stale activeId closure on the same commit.
  useEffect(() => {
    const seqChanged = refreshSeq !== lastRefreshSeqRef.current;
    const idChanged = selectedId !== lastSelectedIdRef.current;
    if (!idChanged && !seqChanged) return;
    lastSelectedIdRef.current = selectedId;
    lastRefreshSeqRef.current = refreshSeq;
    if (selectedId) {
      setDirty(false);
      appliedDefIdRef.current = null;
      setActiveId(selectedId);
      setReloadToken(n => n + 1);
    }
  }, [selectedId, refreshSeq, setDirty]);

  const [watchlistMarketsById, setWatchlistMarketsById] = useState<Record<string, MarketKind[]>>({});

  // Resolve member markets for a watchlist scope so field/formula filtering matches actual watchlist instruments.
  const activeWatchlistId = scopeObj.kind === "watchlist" && typeof scopeObj.watchlistId === "string"
    ? scopeObj.watchlistId
    : marketScope.startsWith("watchlist:")
      ? marketScope.slice("watchlist:".length)
      : null;

  useEffect(() => {
    if (!activeWatchlistId || activeWatchlistId in watchlistMarketsById) return;
    let cancelled = false;
    void createClient(ctx).read_watchlist({
      view: "one",
      watchlistId: activeWatchlistId,
      includeQuotes: false,
      limit: 500,
    }).then(res => {
      if (cancelled || res.view !== "one") return;
      const inferred = inferMarketKindsFromInstruments(res.members.map(m => m.instrument));
      setWatchlistMarketsById(prev => ({ ...prev, [activeWatchlistId]: inferred }));
    }).catch(() => undefined);
    return () => { cancelled = true; };
  }, [ctx, activeWatchlistId, watchlistMarketsById]);

  // Complete deferred scope cleanup once an uncached watchlist's member markets finish resolving.
  useEffect(() => {
    const pendingId = pendingWatchlistCleanupRef.current;
    if (!pendingId || pendingId !== activeWatchlistId || !(pendingId in watchlistMarketsById)) return;
    pendingWatchlistCleanupRef.current = null;
    const resolvedKinds = watchlistMarketsById[pendingId] ?? [];
    setConditions(prev => pruneScreenStateForMarkets({
      conditions: prev, formula: "pct > 0", sort: null, kinds: resolvedKinds,
    }).conditions);
    setFormula(prev => pruneScreenStateForMarkets({
      conditions: [], formula: prev, sort: null, kinds: resolvedKinds,
    }).formula);
    const nextSortVal = pruneScreenStateForMarkets({
      conditions: [], formula: "pct > 0", sort: sortRef.current, kinds: resolvedKinds,
    }).sort;
    if (nextSortVal !== sortRef.current) {
      sortRef.current = nextSortVal;
      setSort(nextSortVal);
    }
  }, [activeWatchlistId, watchlistMarketsById]);

  const resultInferredMarkets = useMemo(() => {
    if (!result || !result.rows.length) return [] as MarketKind[];
    const colNames = result.columns.map(c => c.name);
    const vIdx = colNames.indexOf("venueId");
    const sIdx = colNames.indexOf("symbol");
    const mtIdx = colNames.indexOf("marketType");
    const acIdx = colNames.indexOf("assetClass");
    const sample = result.rows.slice(0, 200).map(raw => ({
      venueId: vIdx >= 0 ? raw[vIdx] : undefined,
      symbol: sIdx >= 0 ? raw[sIdx] : undefined,
      marketType: mtIdx >= 0 ? raw[mtIdx] : undefined,
      assetClass: acIdx >= 0 ? raw[acIdx] : undefined,
    }));
    return inferMarketKindsFromInstruments(sample);
  }, [result]);

  const activeMarketKinds = useMemo(() => {
    const wlMarkets = activeWatchlistId ? watchlistMarketsById[activeWatchlistId] : undefined;
    const direct = marketKindsOf(marketScope, scopeObj, wlMarkets);
    if (direct.length > 0) return direct;
    return resultInferredMarkets;
  }, [marketScope, scopeObj, activeWatchlistId, watchlistMarketsById, resultInferredMarkets]);

  const allowedCondFields = useMemo(
    () => allowedCondFieldsForMarkets(activeMarketKinds),
    [activeMarketKinds],
  );
  const groupedCondFields = useMemo(
    () => COND_GROUPS.map(g => ({ ...g, fields: allowedCondFields.filter(f => f.group === g.key) })).filter(g => g.fields.length > 0),
    [allowedCondFields],
  );
  const failedCryptoSources = useMemo(
    () => sources.filter(s => CRYPTO_SOURCE_IDS.has(s.source.sourceId) && isEnabledSourceBroken(s)),
    [sources],
  );

  const flashSavedFeedback = useCallback((label: string) => {
    if (savedTimerRef.current != null) window.clearTimeout(savedTimerRef.current);
    setSavedFeedback(label);
    savedTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setSavedFeedback(null);
    }, 3000);
  }, []);

  const loadCatalog = useCallback(async () => {
    try {
      const [pRes, sRes, lRes, srcRes] = await Promise.all([
        panelCall<{ presets: PresetDef[] }>(ctx, "board_presets", {}),
        createClient(ctx).read_screen({ view: "list" }),
        panelCall<{
          markets: { id: string; name: string; market: string; venue?: string; marketType?: string }[];
          watchlists?: { id: string; name: string; count: number }[];
        }>(ctx, "get_lists", {}).catch(() => null),
        panelCall<{ sources: SourceRow[] }>(ctx, "sources", {}).catch(() => null),
      ]);
      if (!mountedRef.current) return;
      setPresets(pRes.presets ?? []);
      if (sRes.view === "list") setSavedScreens(sRes.screens);
      if (srcRes?.sources) setSources(srcRes.sources);
      if (lRes?.markets?.length || lRes?.watchlists?.length) {
        const base = baseScopes();
        const seen = new Set(base.map(x => x.value));
        for (const w of lRes.watchlists ?? []) {
          const val = `watchlist:${w.id}`;
          if (!seen.has(val)) {
            seen.add(val);
            base.push({
              value: val,
              label: w.name,
              group: "watchlist",
              scope: { kind: "watchlist", watchlistId: w.id },
            });
          }
        }
        for (const m of lRes.markets ?? []) {
          if (m.id.startsWith("crypto:") && m.venue && !seen.has(m.id)) {
            seen.add(m.id);
            const isPerp = m.marketType === "swap" || m.marketType === "perpetual" || m.id.endsWith(":swap");
            const isFuture = m.marketType === "future" || m.id.endsWith(":future");
            base.push({
              value: m.id,
              label: m.name,
              group: isPerp ? "perp" : isFuture ? "future" : "spot",
              scope: { kind: "market", market: "crypto", venue: m.venue, ...(m.marketType ? { marketType: m.marketType } : {}) },
            });
          }
        }
        setDynamicScopes(base);
      }
    } catch {
      // Ignore catalog fetch errors until user retries
    }
  }, [ctx]);

  useEffect(() => { void loadCatalog(); }, [loadCatalog, reloadToken]);

  const cancelRunning = useCallback((showNotice = false) => {
    runAbortRef.current?.abort();
    runAbortRef.current = null;
    runReqId.current += 1;
    setRunning(false);
    setPendingRun(false);
    if (showNotice) setNotice(t("Cancelled"));
  }, []);

  const applyDefinition = useCallback((def: {
    id: string; name: string; revision?: number | null; mode: ScreenMode; scope: Record<string, unknown>;
    conditions?: CondRow[] | null;
    formula?: string | null; script?: string | null; scriptPath?: string | null; groupBy?: string | null;
    sortBy?: string | null; sortDir?: "asc" | "desc" | null; columns?: string[] | null;
  }) => {
    runAbortRef.current?.abort();
    runAbortRef.current = null;
    fillAbortRef.current?.abort();
    fillAbortRef.current = null;
    runReqId.current += 1;
    appliedDefIdRef.current = def.id;
    setDirty(false);
    pendingWatchlistCleanupRef.current = null;

    const nextMode: ScreenMode = def.mode === "script" ? "script" : def.mode === "conditions" ? "conditions" : "formula";
    setActiveId(def.id);
    setSavedRevision(def.revision ?? null);
    setTitle(def.name);
    setMode(nextMode);
    setScopeObj(def.scope);
    setMarketScope(scopeKeyOf(def.scope));
    if (def.conditions && def.conditions.length > 0) setConditions(def.conditions);
    else if (nextMode === "conditions") setConditions([{ field: "pct", op: ">", rhs: 0 }]);
    if (def.formula != null) setFormula(def.formula);
    if (def.script != null) setScript(def.script);
    setScriptPath(def.scriptPath ?? null);
    setGroupBy(def.groupBy ?? null);
    setColumns(def.columns && def.columns.length > 0 ? [...def.columns] : null);
    const nextSortVal = resolveSortForDefinition(def, sortRef.current);
    if (nextSortVal !== sortRef.current) {
      sortRef.current = nextSortVal;
      setSort(nextSortVal);
    }
    setResult(null);
    setRunning(false);
    setHasRun(false);
    setPendingRun(nextMode !== "script");
    setFilling(false);
    setProblem(null);
    setNotice(null);
    setMigrationNotice(null);
    setOpenRow(null);
  }, [setDirty]);

  // Load preset definition ONLY when switching to an unapplied preset ID.
  useEffect(() => {
    if (!isPresetScreenId(activeId)) return;
    if (!shouldApplyCatalogDefinition({ activeId, appliedId: appliedDefIdRef.current, dirty: dirtyRef.current })) {
      return;
    }
    const p = presets.find(x => x.id === activeId);
    if (p) applyDefinition(p);
  }, [activeId, presets, applyDefinition]);

  // Load saved screen definition ONLY when switching to an unapplied saved screen ID (independent of presets updates
  // so loadCatalog's setPresets never cancels an in-flight read_screen).
  useEffect(() => {
    if (!isSavedScreenId(activeId)) return;
    if (!shouldApplyCatalogDefinition({ activeId, appliedId: appliedDefIdRef.current, dirty: dirtyRef.current })) {
      return;
    }
    const defSeq = ++loadDefReqId.current;
    void (async () => {
      try {
        const res = await createClient(ctx).read_screen({ view: "one", screenId: activeId });
        if (!mountedRef.current || loadDefReqId.current !== defSeq || dirtyRef.current) return;
        if (res.view === "one") {
          const sc = res.screen;
          applyDefinition({
            id: sc.id,
            name: sc.name,
            revision: sc.revision,
            mode: sc.mode === "draft" ? "conditions" : sc.mode,
            scope: sc.scope,
            conditions: sc.conditions as CondRow[] | null,
            formula: sc.formula,
            script: sc.script,
            scriptPath: sc.scriptPath,
            groupBy: sc.groupBy ?? null,
            sortBy: sc.sortBy ?? null,
            sortDir: sc.sortDir ?? null,
            columns: sc.columns ?? null,
          });
          if (sc.migrationNote) {
            setMigrationNotice(sc.migrationNote);
          }
        }
      } catch (err) {
        if (mountedRef.current && loadDefReqId.current === defSeq) {
          setProblem(errorText(err));
        }
      }
    })();
  }, [ctx, activeId, reloadToken, applyDefinition]);

  const runScreen = useCallback(async (fillMode: "none" | "check" = "check", sortOverride?: Sort | null) => {
    const readyConds = mode === "conditions" ? serializeConditions(conditions) : [];
    if (mode === "conditions" && readyConds.length === 0) {
      setResult(null);
      setRunning(false);
      setPendingRun(false);
      setHasRun(true);
      return;
    }
    runAbortRef.current?.abort();
    const ac = new AbortController();
    runAbortRef.current = ac;
    const seq = ++runReqId.current;
    setRunning(true);
    setPendingRun(false);
    setProblem(null);
    setNotice(null);
    try {
      const activeSort = sortOverride !== undefined ? sortOverride : sortRef.current;
      const payload = buildScreenRequestPayload({
        mode,
        scope: scopeObj,
        conditions: readyConds,
        formula,
        script,
        groupBy,
        sort: activeSort,
        columns,
        fill: fillMode,
      });
      const out = (await ctx.actions.call(
        "market.screen",
        payload as unknown as Json,
        { signal: ac.signal },
      )) as unknown as ContractTypes["screen"]["output"];
      if (!mountedRef.current || runReqId.current !== seq) return;
      if ("rows" in out) setResult(out);
      setHasRun(true);
    } catch (err) {
      if (!mountedRef.current || runReqId.current !== seq) return;
      if (isAbortError(err)) return;
      setResult(null);
      setOpenRow(null);
      setHasRun(true);
      setProblem(errorText(err));
    } finally {
      if (mountedRef.current && runReqId.current === seq) {
        setRunning(false);
        setPendingRun(false);
        if (runAbortRef.current === ac) runAbortRef.current = null;
      }
    }
  }, [ctx, mode, scopeObj, conditions, formula, script, groupBy, columns]);

  // Debounced auto-run for Conditions & Formula with pendingRun flag to avoid 220ms empty-state flash.
  useEffect(() => {
    if (mode === "script") {
      setPendingRun(false);
      return;
    }
    if (shouldApplyCatalogDefinition({ activeId, appliedId: appliedDefIdRef.current, dirty: dirtyRef.current })) {
      return;
    }
    setPendingRun(true);
    const timer = window.setTimeout(() => { void runScreen("check"); }, 220);
    return () => { window.clearTimeout(timer); };
  }, [activeId, mode, scopeObj, conditions, formula, runScreen]);

  useEffect(() => {
    if (!menu) return;
    const close = (event: PointerEvent) => { if (!sideRef.current?.contains(event.target as Node)) setMenu(false); };
    document.addEventListener("pointerdown", close, true);
    return () => document.removeEventListener("pointerdown", close, true);
  }, [menu]);

  const handleModeChange = (next: ScreenMode) => {
    if (next === mode) return;
    // Immediately abort any running query, clear stale errors, and unlock Run button on mode switch.
    cancelRunning(false);
    setDirty(true);
    setProblem(null);
    setNotice(null);
    setMode(next);
    if (next === "conditions" && conditions.length === 0) {
      setConditions([{ field: "pct", op: ">", rhs: 0 }]);
    }
    if (next === "script") {
      setPendingRun(false);
      setHasRun(false);
    } else {
      setPendingRun(true);
    }
  };

  const handleScopeChange = (nextKey: string) => {
    const found = dynamicScopes.find(s => s.value === nextKey);
    const nextScope = found ? found.scope : { kind: "market", market: nextKey };
    const nextWlId = nextScope.kind === "watchlist" && typeof nextScope.watchlistId === "string"
      ? nextScope.watchlistId
      : nextKey.startsWith("watchlist:")
        ? nextKey.slice("watchlist:".length)
        : null;
    const wlCached = Boolean(nextWlId && nextWlId in watchlistMarketsById);
    const nextKinds = marketKindsOf(nextKey, nextScope, wlCached && nextWlId ? watchlistMarketsById[nextWlId] : undefined);
    const hasResolvedNext = nextWlId ? wlCached : nextKinds.length > 0;
    pendingWatchlistCleanupRef.current = nextWlId && !wlCached ? nextWlId : null;

    fillAbortRef.current?.abort();
    fillAbortRef.current = null;
    setFilling(false);
    setDirty(true);

    const activePreset = isPresetScreenId(activeId) ? presets.find(p => p.id === activeId) : null;
    const boundKey = activePreset ? scopeKeyOf(activePreset.scope) : marketScope;
    const boundKinds = activePreset ? marketKindsOf(boundKey, activePreset.scope) : activeMarketKinds;
    const kindsEqual = boundKinds.length === nextKinds.length && boundKinds.every(k => nextKinds.includes(k));
    const scopeChangedMarket = Boolean(
      activePreset?.scope.pool
      || !kindsEqual
      || String(scopeObj.market || "").toLowerCase() !== String(nextScope.market || "").toLowerCase()
      || String(scopeObj.kind || "") !== String(nextScope.kind || ""),
    );
    if ((isPresetScreenId(activeId) || isSavedScreenId(activeId)) && scopeChangedMarket) {
      setActiveId("custom");
      setSavedRevision(null);
      appliedDefIdRef.current = "custom";
      setTitle(t("Custom screen"));
      setGroupBy(null);
      setColumns(null);
    }

    if (hasResolvedNext) {
      const pruned = pruneScreenStateForMarkets({
        conditions,
        formula,
        sort: sortRef.current,
        kinds: nextKinds,
      });
      if (pruned.sort !== sortRef.current) {
        sortRef.current = pruned.sort;
        setSort(pruned.sort);
      }
      setConditions(pruned.conditions);
      setFormula(pruned.formula);
    }

    setResult(null);
    setHasRun(false);
    setPendingRun(mode !== "script");
    setOpenRow(null);
    setProblem(null);
    setNotice(null);
    setMarketScope(nextKey);
    setScopeObj(nextScope);
  };

  const handleSortKey = (key: string) => {
    const next = nextSort(sort, key);
    sortRef.current = next;
    setSort(next);
    // Re-query backend so sorting applies across the full matched universe rather than only the current 200 rows.
    void runScreen("none", next);
  };

  const retryFailedCrypto = async () => {
    const ids = failedCryptoSources.map(s => s.source.sourceId);
    if (!ids.length) return;
    setRetryingSources(true);
    setProblem(null);
    try {
      await marketCall(ctx, "write_source", { operation: { op: "test", sources: [ids[0]!, ...ids.slice(1)] } });
      await loadCatalog();
      if (mode !== "script") void runScreen("check");
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setRetryingSources(false);
    }
  };

  const updateCondition = (index: number, patch: Partial<CondRow>) => {
    setDirty(true);
    setConditions(prev => prev.map((row, i) => (i === index ? { ...row, ...patch, label: undefined } : row)));
  };

  const removeCondition = (index: number) => {
    setDirty(true);
    setConditions(prev => prev.filter((_, j) => j !== index));
  };

  const appendCondition = () => {
    const used = new Set(conditions.map(c => c.field));
    const pick = allowedCondFields.find(f => !used.has(f.value))
      ?? allowedCondFields.find(f => f.value === "pct")
      ?? allowedCondFields[0];
    if (!pick) return;
    setDirty(true);
    setConditions(prev => [...prev, { field: pick.value, op: ">", rhs: parseCondScalar(pick.defaultRhs) }]);
  };

  const rows: ScreenRowObj[] = useMemo(() => {
    if (!result) return [];
    const colNames = result.columns.map(c => c.name);
    return result.rows.map(raw => {
      const obj: Record<string, unknown> = {};
      colNames.forEach((c, i) => { obj[c] = raw[i]; });
      return obj as ScreenRowObj;
    });
  }, [result]);

  keys.current = event => {
    if (event.key === "Escape") {
      if (saveDialog.open) { setSaveDialog(prev => ({ ...prev, open: false })); return true; }
      if (menu) { setMenu(false); return true; }
      if (openRow) { setOpenRow(null); return true; }
    }
    if (event.key === "Enter" && openRow) { openInstrumentInChart(ctx, toBoardInst(openRow)); return true; }
    return false;
  };

  // Abortable missing-history polling loop (aborted on unmount, screen switch, or scope change).
  const startMissingFetch = useCallback(async (mh: MissingHistory) => {
    fillAbortRef.current?.abort();
    const ac = new AbortController();
    fillAbortRef.current = ac;
    setFilling(true);
    setFillProgress(5);
    setProblem(null);
    try {
      const req: Record<string, unknown> = {
        data: [{ kind: "bars", timeframe: "1d" }],
        start: mh.start,
        end: mh.end,
        billing: "free",
      };
      if (mh.symbols.length && (mh.needed <= 200 || scopeObj.kind === "watchlist" || scopeObj.kind === "instruments")) {
        req.symbols = mh.symbols.slice(0, 10000);
      } else if (Array.isArray(scopeObj.symbols) && scopeObj.symbols.length) {
        req.symbols = scopeObj.symbols.slice(0, 10000);
      } else if (scopeObj.venue) {
        const ven = String(scopeObj.venue);
        const rawMt = scopeObj.marketType ? String(scopeObj.marketType).toLowerCase() : "";
        const mt = rawMt === "perpetual" || rawMt === "perp" ? "swap" : rawMt;
        if (String(scopeObj.market || "").toLowerCase() === "crypto" || CRYPTO_SOURCE_IDS.has(ven.toLowerCase())) {
          req.market = mt ? `crypto:${ven}:${mt}` : `crypto:${ven}`;
        } else {
          req.market = ven;
        }
      } else if (scopeObj.market) {
        const mkt = String(scopeObj.market);
        const rawMt = scopeObj.marketType ? String(scopeObj.marketType).toLowerCase() : "";
        const mt = rawMt === "perpetual" || rawMt === "perp" ? "swap" : rawMt;
        req.market = mkt.toLowerCase() === "crypto" && mt ? `crypto:${mt}` : mkt;
      } else {
        req.market = marketScope;
      }
      const ref = await createClient(ctx).fetch(req as ContractTypes["fetch"]["input"]);
      for (;;) {
        if (ac.signal.aborted || !mountedRef.current) return;
        const task = await Platform.createClient(ctx)["tasks.get"]({ taskId: ref.taskId });
        if (ac.signal.aborted || !mountedRef.current) return;
        const prog = task.progress as { fraction?: number; done?: number; total?: number } | undefined;
        if (prog && typeof prog.fraction === "number") {
          setFillProgress(Math.max(5, Math.min(99, Math.round(prog.fraction * 100))));
        } else if (prog && typeof prog.done === "number" && typeof prog.total === "number" && prog.total > 0) {
          setFillProgress(Math.max(5, Math.min(99, Math.round((prog.done / prog.total) * 100))));
        }
        if (task.state === "completed") break;
        if (task.state !== "running") throw task.error ?? new Error(task.state);
        await abortableSleep(250, ac.signal);
      }
      if (ac.signal.aborted || !mountedRef.current) return;
      setFillProgress(100);
      await runScreen("none");
    } catch (err) {
      if (!isAbortError(err) && mountedRef.current && fillAbortRef.current === ac) {
        setProblem(errorText(err));
      }
    } finally {
      if (mountedRef.current && fillAbortRef.current === ac) {
        setFilling(false);
        fillAbortRef.current = null;
      }
    }
  }, [ctx, marketScope, scopeObj, runScreen]);

  useEffect(() => {
    const missing = result?.missingHistory;
    if (!missing || filling || missing.needed <= 0 || missing.estimatedSeconds > 60) return;
    const sig = `${marketScope}|${missing.start}|${missing.end}|${missing.needed}`;
    if (autoFilledSig.current === sig) return;
    autoFilledSig.current = sig;
    void startMissingFetch(missing);
  }, [result?.missingHistory, filling, marketScope, startMissingFetch]);

  const executeWriteScreen = async (nameToSave: string, createNew: boolean) => {
    setSaving(true);
    setProblem(null);
    setNotice(null);
    try {
      const operation = buildWriteScreenOperation({
        activeId,
        revision: savedRevision,
        name: nameToSave,
        mode,
        scope: scopeObj,
        conditions,
        formula,
        script,
        createNew,
        groupBy,
        sort: sortRef.current,
        columns,
      });
      const res = await createClient(ctx).write_screen({ operation });
      if (!mountedRef.current) return;
      if (res.screen) {
        appliedDefIdRef.current = res.screen.id;
        setDirty(false);
        setActiveId(res.screen.id);
        setSavedRevision(res.screen.revision);
        setTitle(res.screen.name);
        setScriptPath(res.screen.scriptPath ?? null);
        setSaveDialog(prev => ({ ...prev, open: false }));
        setMigrationNotice(null);
        const msg = mode === "script" ? t("Saved script") : t("Saved screen");
        setNotice(msg);
        flashSavedFeedback(t("Saved"));
        await loadCatalog();
      }
    } catch (err) {
      if (mountedRef.current) setProblem(errorText(err));
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  };

  const handleSaveClick = () => {
    const action = planScreenSaveAction(activeId, false);
    if (action === "update_in_place") {
      void executeWriteScreen(title, false);
      return;
    }
    const isPreset = isPresetScreenId(activeId);
    setSaveDialog({
      open: true,
      title: isPreset ? t("Save preset as new screen") : t("Save screen"),
      name: suggestCopyScreenName(title, isPreset),
    });
  };

  const handleSaveAsClick = () => {
    setSaveDialog({
      open: true,
      title: t("Save screen as"),
      name: suggestCopyScreenName(title, true),
    });
  };

  const saveAsWatchlist = async () => {
    if (!rows.length) return;
    setProblem(null);
    try {
      const symbols = rows
        .slice(0, 500)
        .map(r => (r.instrumentId && !r.instrumentId.startsWith("live-") ? r.instrumentId : canonicalScreenSymbol(r)))
        .filter(Boolean);
      if (!symbols.length) return;
      await createClient(ctx).write_watchlist({
        operation: {
          op: "create",
          name: `${title} (${rows.length})`,
          sections: [{ name: t("Matches"), symbols }],
        },
      });
      setNotice(t("Saved as watchlist"));
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const exportParquet = async () => {
    setProblem(null);
    try {
      const payload: Record<string, unknown> = { mode, scope: scopeObj, timeframe: "1d", format: "file" };
      if (mode === "conditions") payload.conditions = serializeConditions(conditions);
      else if (mode === "formula") payload.formula = formula;
      else payload.script = script;
      const out = await createClient(ctx).screen(payload as ContractTypes["screen"]["input"]);
      if ("file" in out) setNotice(t("Exported {n} rows", { n: out.total }));
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const menuSections = useMemo(() => {
    const q = menuQuery.trim().toLowerCase();
    const out: [string, MenuSectionItem[]][] = [];
    if (savedScreens.length) {
      const mine = savedScreens.filter(s => s.name.toLowerCase().includes(q)).map(s => ({
        id: s.id,
        label: s.name,
        onPick: () => {
          setMenu(false);
          setDirty(false);
          appliedDefIdRef.current = null;
          setActiveId(s.id);
        },
      }));
      if (mine.length) out.push([t("My screens"), mine]);
    }
    const bySec = new Map<string, PresetDef[]>();
    for (const p of presets) {
      if (q && !p.name.toLowerCase().includes(q)) continue;
      bySec.set(p.section, [...(bySec.get(p.section) ?? []), p]);
    }
    for (const [sec, listP] of bySec.entries()) {
      out.push([sec, listP.map(p => ({
        id: p.id,
        label: p.name,
        onPick: () => { setMenu(false); applyDefinition(p); },
      }))]);
    }
    return out;
  }, [presets, savedScreens, menuQuery, applyDefinition]);

  return <div className="mkb-pg" ref={rootRef}>
    <ScreenerEditor
      sideRef={sideRef}
      title={title}
      activeId={activeId}
      mode={mode}
      marketScope={marketScope}
      dynamicScopes={dynamicScopes}
      conditions={conditions}
      formula={formula}
      script={script}
      scriptPath={scriptPath}
      result={result}
      running={running}
      saving={saving}
      savedFeedback={savedFeedback}
      filling={filling}
      fillProgress={fillProgress}
      problem={problem}
      notice={notice ?? migrationNotice}
      menu={menu}
      menuQuery={menuQuery}
      menuSections={menuSections}
      allowedCondFields={allowedCondFields}
      groupedCondFields={groupedCondFields}
      failedCryptoSources={failedCryptoSources}
      retryingSources={retryingSources}
      saveDialog={saveDialog}
      onToggleMenu={() => setMenu(v => !v)}
      onMenuQueryChange={setMenuQuery}
      onNewScreen={() => {
        setMenu(false);
        cancelRunning(false);
        fillAbortRef.current?.abort();
        setDirty(true);
        appliedDefIdRef.current = "new";
        setActiveId("new");
        setSavedRevision(null);
        setTitle(t("New screen"));
        setMode("conditions");
        setConditions([{ field: "pct", op: ">", rhs: 0 }]);
        setGroupBy(null);
        setColumns(null);
        setSort({ key: "pct", dir: -1 });
        setResult(null);
        setHasRun(false);
        setPendingRun(true);
        setProblem(null);
        setNotice(null);
        setMigrationNotice(null);
      }}
      onScopeChange={handleScopeChange}
      onModeChange={handleModeChange}
      onFormulaChange={val => { setDirty(true); setMigrationNotice(null); setFormula(val); }}
      onScriptChange={val => { setDirty(true); setScript(val); }}
      onUpdateCondition={updateCondition}
      onRemoveCondition={removeCondition}
      onAppendCondition={appendCondition}
      onRun={() => void runScreen("check")}
      onCancelRun={() => cancelRunning(true)}
      onSave={handleSaveClick}
      onSaveAs={handleSaveAsClick}
      onStartMissingFetch={mh => void startMissingFetch(mh)}
      onRetryFailedCrypto={() => void retryFailedCrypto()}
      onOpenNetworkSettings={() => ctx.platform?.settings?.open("general")}
      onOpenCommunityScreeners={() => {
        setMenu(false);
        ctx.platform?.community?.open({ half: "discover", category: "screener" });
      }}
      onSaveDialogNameChange={name => setSaveDialog(prev => ({ ...prev, name }))}
      onSaveDialogClose={() => setSaveDialog(prev => ({ ...prev, open: false }))}
      onSaveDialogConfirm={() => void executeWriteScreen(saveDialog.name, true)}
    />
    <ScreenerResults
      result={result}
      rows={rows}
      groupBy={groupBy}
      sort={sort}
      openRow={openRow}
      mode={mode}
      running={running}
      pendingRun={pendingRun}
      hasRun={hasRun}
      problem={problem}
      onPickRow={setOpenRow}
      onSortKey={handleSortKey}
      onRetry={() => void runScreen("check")}
      onSaveAsWatchlist={() => void saveAsWatchlist()}
      onExportParquet={() => void exportParquet()}
    />
    {openRow && narrow && <div className="mkb-drawer-scrim" onClick={() => setOpenRow(null)} />}
    {openRow && <Detail place={narrow ? "drawer" : "side"} r={toBoardInst(openRow)} w={narrow ? 360 : 412} onClose={() => setOpenRow(null)} />}
  </div>;
}
