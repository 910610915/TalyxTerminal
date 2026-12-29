/* Strategy settings state: data defaults, backend capabilities, effective RunSettings, atomic single-request save, and diff tracking. */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import { historyBoundary, type HistoryBoundary } from "../DataSettings";
import { t } from "../i18n";
import {
  dataReady,
  type Api, type DataDefaults, type DataSettings, type LibraryItemSummary, type ObjectDetail, type Parameter, type ParamValue, type ResearchPatch,
} from "../objects";
import type { Draft } from "../shared/draft";
import { dataDiffEntries, refDiffEntries, useRunIdentity, type DiffEntry } from "../shared/Workbench";
import { isActive, type RunSettingsView, type StrategyRun } from "./api";
import { useStrategyCapabilities, type EventMode, type IntrabarMode, type StrategyCapabilities } from "./capabilities";
import { executionModePatch, formatRunFieldValue, mergeEffective, mergeRun, normalizeExecutionRun, pruneRunForView, readRunPath, RUN_FIELD_LABELS, runPatch, stored_of } from "./runSettings";
import { differing, paramLabel } from "./Settings";
import { WALK_DEFAULT, type WalkSettings } from "./validation/useValidation";

/** Build one atomic `ResearchPatch` combining optional `data` and `run` updates so `eventMode` + `timeframe` never race across two saves. */
const STREAM_MODE_RUN_KEYS = ["eventMode", "intrabar", "magnifierTimeframe", "tickKind"] as const;

function touchesStreamMode(patch: Record<string, unknown> | null | undefined): boolean {
  return Boolean(patch && STREAM_MODE_RUN_KEYS.some(key => key in patch));
}

/** Clear an explicit `capital` override when set back to the active market default so universe switches stay dynamic. */
export function normalizeRunEditPatch(
  patch: Record<string, unknown>,
  defaults?: Pick<RunSettingsView["defaults"], "capital"> | null,
): Record<string, unknown> {
  if (!defaults || !Object.hasOwn(patch, "capital")) return patch;
  if (patch.capital === defaults.capital) {
    return { ...patch, capital: null };
  }
  return patch;
}

export function buildAtomicSettingsPatch(opts: {
  baseRun: Record<string, any>;
  currentStoredRun: Record<string, any>;
  view: Pick<RunSettingsView, "applicable" | "strategyCapabilities"> | null;
  strategyCapabilities?: StrategyCapabilities | null;
  nextData?: DataSettings | null;
  runUpdates?: Record<string, unknown> | null;
}): { patch: ResearchPatch; nextStoredRun: Record<string, any> } {
  let nextStoredRun = opts.currentStoredRun;
  const patch: ResearchPatch = {};
  if (opts.nextData) {
    patch.data = opts.nextData;
  }
  if (opts.runUpdates && Object.keys(opts.runUpdates).length > 0) {
    const caps = opts.strategyCapabilities ?? opts.view?.strategyCapabilities ?? null;
    const normalizedPatch = executionModePatch(opts.runUpdates, caps);
    const merged = mergeRun(opts.currentStoredRun, normalizedPatch);
    nextStoredRun = opts.view ? pruneRunForView(merged, opts.view, opts.nextData?.timeframe) : normalizeExecutionRun(merged, caps);
    patch.run = runPatch(opts.baseRun, nextStoredRun);
  }
  return { patch, nextStoredRun };
}

function useDataDefaults(api: Api, objectId: string, data: DataSettings) {
  const [defaults, setDefaults] = useState<{ value: DataDefaults | null; error: string | null; boundary: HistoryBoundary | null }>({
    value: null,
    error: null,
    boundary: null,
  });
  const dataKey = JSON.stringify({
    ...data,
    filingDateMode: undefined,
    rawFinancials: undefined,
    freezeId: undefined,
  });
  const prevObjectIdRef = useRef<string>(objectId);
  useEffect(() => {
    let live = true;
    const objectChanged = prevObjectIdRef.current !== objectId;
    prevObjectIdRef.current = objectId;
    if (!dataReady(data)) {
      setDefaults({ value: null, error: null, boundary: null });
      return;
    }
    if (objectChanged) {
      setDefaults({ value: null, error: null, boundary: null });
    }
    void api.defaults(objectId).then(
      value => { if (live) setDefaults({ value, error: null, boundary: null }); },
      reason => {
        if (live) {
          setDefaults({
            value: null,
            error: reason instanceof Error ? reason.message : String(reason),
            boundary: reason instanceof ContractError ? historyBoundary(reason.code, reason.value.details) : null,
          });
        }
      },
    );
    return () => { live = false; };
  }, [api, objectId, dataKey]);
  return defaults;
}

function computeChangedKeys(
  settingsView: RunSettingsView | null,
  run: StrategyRun | null,
  params: Record<string, ParamValue>,
  parameters: Parameter[],
): Set<string> {
  if (!run || !settingsView || isActive(run)) return new Set<string>();
  const out = differing(settingsView.effective, run.settings.run ?? {});
  out.delete("exchange.maxLeverage");
  out.delete("costs.feeSource");
  for (const item of parameters) {
    if (JSON.stringify(params[item.name] ?? item.default) !== JSON.stringify(run.settings.params[item.name] ?? item.default)) {
      out.add(`param:${item.name}`);
    }
  }
  return out;
}

function computeSettingDiffs(
  changed: Set<string>,
  settingsView: RunSettingsView | null,
  run: StrategyRun | null,
  params: Record<string, ParamValue>,
  parameters: Parameter[],
): DiffEntry[] {
  if (!run || !settingsView || isActive(run)) return [];
  const out: DiffEntry[] = [];
  for (const key of changed) {
    if (key.startsWith("param:")) {
      const name = key.slice("param:".length);
      const item = parameters.find(p => p.name === name);
      const label = item ? paramLabel(item).label : name;
      const before = run.settings.params[name] ?? item?.default;
      const after = params[name] ?? item?.default;
      if ((before !== null && typeof before === "object") || (after !== null && typeof after === "object")) {
        out.push({ label, detail: t("Setting changed") });
      } else {
        out.push({ label, before: formatRunFieldValue(key, before), after: formatRunFieldValue(key, after) });
      }
    } else {
      const label = Object.hasOwn(RUN_FIELD_LABELS, key) ? RUN_FIELD_LABELS[key] : key;
      const before = readRunPath(run.settings.run as Record<string, any>, key) ?? readRunPath(settingsView.defaults as Record<string, any>, key);
      const after = readRunPath(settingsView.effective as Record<string, any>, key);
      out.push({ label, before: formatRunFieldValue(key, before), after: formatRunFieldValue(key, after) });
    }
  }
  return out;
}

function useValidationRanges(objectId: string) {
  const [ranges, setRanges] = useState<Record<string, string>>({});
  const rangesRef = useRef<Record<string, string>>({});
  rangesRef.current = ranges;
  useEffect(() => {
    rangesRef.current = {};
    setRanges({});
  }, [objectId]);

  const [walkSettings, setWalkSettings] = useState<WalkSettings>(WALK_DEFAULT);
  const setRange = useCallback((name: string, text: string | null) => {
    const next = { ...rangesRef.current };
    if (text === null) delete next[name];
    else next[name] = text;
    rangesRef.current = next;
    setRanges(next);
  }, []);

  return { ranges, rangesRef, setRanges, setRange, walkSettings, setWalkSettings };
}

function useAutoAlignEventMode(
  detail: ObjectDetail,
  draftDirty: boolean,
  strategyCapabilities: StrategyCapabilities | null,
  saveDataAndRun: (nextData: DataSettings | null, runUpdates?: Record<string, unknown> | null) => Promise<ObjectDetail>,
) {
  const autoAlignKeyRef = useRef<string>("");
  useEffect(() => {
    if (draftDirty) return;
    const codeCaps = strategyCapabilities?.codeCapabilities;
    if (!codeCaps?.parsed || !codeCaps.hasEventHandler) return;
    const rawStoredMode = (detail.settings.run?.eventMode ?? "bars") as EventMode;
    if (codeCaps.supportedEventModes.includes(rawStoredMode)) return;
    const targetMode = codeCaps.recommendedEventMode;
    if (!targetMode || targetMode === rawStoredMode) return;
    const targetOpt = strategyCapabilities?.eventModes.find(m => m.id === targetMode);
    if (targetOpt && !targetOpt.enabled) return;
    const alignKey = `${detail.id}:${detail.projectDigest ?? ""}:${rawStoredMode}->${targetMode}`;
    if (autoAlignKeyRef.current === alignKey) return;
    autoAlignKeyRef.current = alignKey;
    void saveDataAndRun(null, executionModePatch({ eventMode: targetMode }, strategyCapabilities)).catch(() => {
      autoAlignKeyRef.current = "";
    });
  }, [detail.id, detail.projectDigest, detail.settings.run?.eventMode, draftDirty, strategyCapabilities, saveDataAndRun]);
}

function resolveExecutionModes(
  storedRun: Record<string, any>,
  settingsView: RunSettingsView | null,
  strategyCapabilities: StrategyCapabilities | null,
): { currentEventMode: EventMode; currentIntrabar: IntrabarMode } {
  return {
    currentEventMode: (
      storedRun.eventMode ?? settingsView?.effective.eventMode ?? strategyCapabilities?.defaults.eventMode ?? "bars"
    ) as EventMode,
    currentIntrabar: (
      storedRun.intrabar ?? settingsView?.effective.intrabar ?? strategyCapabilities?.defaults.intrabar ?? "ohlc"
    ) as IntrabarMode,
  };
}

/** Strip `"liquidations"` from `data.extras` when switching into a tick or intrabar-tick execution mode. */
export function stripLiquidationsForTickMode(
  data: DataSettings,
  run: { eventMode?: string; intrabar?: string } | null | undefined,
): DataSettings | null {
  const isTick = run?.eventMode === "quotes" || run?.eventMode === "trades" || run?.intrabar === "tick";
  if (!isTick) return null;
  const curExtras = (data as { extras?: string[] | null }).extras;
  if (!Array.isArray(curExtras) || !curExtras.includes("liquidations")) return null;
  const filtered = curExtras.filter(k => k !== "liquidations");
  return {
    ...data,
    extras: filtered.length ? filtered : null,
    ...(data.freezeId ? { freezeId: null } : {}),
  } as unknown as DataSettings;
}

export interface UseStrategySettingsArgs {
  ctx: ModuleContext;
  api: Api;
  detail: ObjectDetail;
  draft: Draft;
  run: StrategyRun | null;
  codeDirty: boolean;
  saved: (next: ObjectDetail) => void;
  fail: (reason: unknown) => void;
}

export function useStrategySettings({
  ctx, api, detail, draft, run, codeDirty, saved, fail,
}: UseStrategySettingsArgs) {
  const data = detail.settings.data;
  const defaults = useDataDefaults(api, detail.id, data);
  const [storedRun, setStoredRun] = useState<Record<string, any>>(detail.settings.run ?? {});
  useEffect(() => {
    if (!draft.dirty) setStoredRun(detail.settings.run ?? {});
  }, [detail, draft]);

  const strategyCapabilities: StrategyCapabilities | null = useStrategyCapabilities(
    ctx,
    data,
    defaults.value,
    true,
    { objectId: detail.id, projectDigest: detail.projectDigest ?? null, run: storedRun },
  );

  const enrichedView = useMemo(() => {
    const view = defaults.value?.strategy;
    if (!view) return null;
    return strategyCapabilities ? { ...view, strategyCapabilities } : view;
  }, [defaults.value?.strategy, strategyCapabilities]);

  const settingsView = useMemo<RunSettingsView | null>(() => {
    if (!enrichedView) return null;
    const pruned = pruneRunForView(storedRun, enrichedView, data.timeframe);
    return {
      ...enrichedView,
      objectId: detail.id,
      stored: pruned,
      effective: mergeEffective(enrichedView.defaults, pruned),
    };
  }, [detail.id, enrichedView, storedRun, data.timeframe]);

  const editRun = useCallback((patch: Record<string, unknown>) => {
    const caps = strategyCapabilities ?? enrichedView?.strategyCapabilities ?? null;
    const normalized = executionModePatch(normalizeRunEditPatch(patch, enrichedView?.defaults), caps);
    const merged = mergeRun(storedRun, normalized);
    const next = enrichedView ? pruneRunForView(merged, enrichedView, data.timeframe) : normalizeExecutionRun(merged, caps);
    setStoredRun(next);
    const runDelta = runPatch(detail.settings.run ?? {}, next);
    const activeData = (draft.snapshot?.data as DataSettings | undefined) ?? data;
    const stripped = stripLiquidationsForTickMode(activeData, next);
    const dataDelta = stripped ?? (activeData.freezeId && touchesStreamMode(patch) ? { ...activeData, freezeId: null } : undefined);
    draft.change(dataDelta ? { data: dataDelta, run: runDelta } : { run: runDelta });
  }, [enrichedView, strategyCapabilities, storedRun, draft, detail.settings.run, data]);

  /** Atomically persist `data` and/or `run` updates in a single `draft.save` request (eliminates `eventMode` + `timeframe` double-save race). */
  const saveDataAndRun = useCallback(async (
    nextData: DataSettings | null,
    runUpdates?: Record<string, unknown> | null,
  ): Promise<ObjectDetail> => {
    let effNextData = nextData ?? (data.freezeId && touchesStreamMode(runUpdates) ? { ...data, freezeId: null } : null);
    const preview = buildAtomicSettingsPatch({
      baseRun: detail.settings.run ?? {},
      currentStoredRun: storedRun,
      view: enrichedView,
      strategyCapabilities,
      nextData: effNextData,
      runUpdates,
    });
    const stripped = stripLiquidationsForTickMode(effNextData ?? data, preview.nextStoredRun);
    if (stripped) {
      effNextData = stripped;
    }
    const { patch, nextStoredRun } = stripped
      ? buildAtomicSettingsPatch({
          baseRun: detail.settings.run ?? {},
          currentStoredRun: storedRun,
          view: enrichedView,
          strategyCapabilities,
          nextData: effNextData,
          runUpdates,
        })
      : preview;
    if (runUpdates && Object.keys(runUpdates).length > 0) {
      setStoredRun(nextStoredRun);
    }
    const refreshed = await draft.save(patch);
    saved(refreshed);
    return refreshed;
  }, [detail.settings.run, storedRun, enrichedView, strategyCapabilities, draft, saved, data]);

  useAutoAlignEventMode(detail, draft.dirty, strategyCapabilities, saveDataAndRun);

  // Single source of truth for eventMode / intrabar: `run` (never fallback to `data.eventMode`).
  const { currentEventMode, currentIntrabar } = resolveExecutionModes(storedRun, settingsView, strategyCapabilities);

  const [params, setParams] = useState<Record<string, ParamValue>>({ ...detail.settings.params });
  useEffect(() => {
    if (!draft.dirty) setParams({ ...detail.settings.params });
  }, [detail, draft]);

  const editParam = useCallback((name: string, value: ParamValue) => {
    const next = { ...params, [name]: value };
    setParams(next);
    draft.change({ params: next });
  }, [params, draft]);

  const changed = useMemo(
    () => computeChangedKeys(settingsView, run, params, detail.parameters),
    [settingsView, run, params, detail.parameters],
  );

  const revertSettings = useCallback(() => {
    if (!run) return;
    const rawRun = stored_of(run.settings.run ?? {}, settingsView);
    const nextRun = enrichedView ? pruneRunForView(rawRun, enrichedView, data.timeframe) : normalizeExecutionRun(rawRun, strategyCapabilities);
    setStoredRun(nextRun);
    setParams({ ...run.settings.params });
    const activeData = (draft.snapshot?.data as DataSettings | undefined) ?? data;
    const stripped = stripLiquidationsForTickMode(activeData, nextRun);
    const patch: ResearchPatch = {
      run: runPatch(detail.settings.run ?? {}, nextRun),
      params: run.settings.params,
      ...(stripped ? { data: stripped } : {}),
    };
    void draft.save(patch).then(saved, fail);
  }, [run, settingsView, enrichedView, strategyCapabilities, draft, detail.settings.run, data, saved, fail]);

  const [library, setLibrary] = useState<LibraryItemSummary[] | null>(null);
  const needsLibrary = detail.parameters.some(item => item.type === "library");
  useEffect(() => {
    if (needsLibrary) void api.library().then(value => setLibrary(value.items), fail);
  }, [api, needsLibrary, fail]);

  const validationRanges = useValidationRanges(detail.id);

  const runIdentity = useRunIdentity(ctx, run && !isActive(run) ? run.id : null, run?.projectDigest);
  const codeChanged = Boolean(
    run && !isActive(run) && (codeDirty || (detail.projectDigest && runIdentity?.projectDigest && detail.projectDigest !== runIdentity.projectDigest)),
  );
  const dataDiffs = useMemo(() => (run && !isActive(run) ? dataDiffEntries(data, run.settings.data) : []), [data, run]);
  const refDiffs = useMemo(
    () => (run && !isActive(run) ? refDiffEntries(detail.refs, detail.libraryInputs, runIdentity?.bindings) : []),
    [run, detail.refs, detail.libraryInputs, runIdentity?.bindings],
  );
  const settingDiffs = useMemo(
    () => computeSettingDiffs(changed, settingsView, run, params, detail.parameters),
    [changed, settingsView, run, params, detail.parameters],
  );
  const diffItems = useMemo<DiffEntry[]>(() => [
    ...settingDiffs, ...dataDiffs, ...(codeChanged ? [{ label: t("Code"), detail: t("Project files changed") }] : []), ...refDiffs,
  ], [settingDiffs, dataDiffs, codeChanged, refDiffs]);

  return {
    defaults,
    strategyCapabilities,
    storedRun,
    setStoredRun,
    settingsView,
    currentEventMode,
    currentIntrabar,
    params,
    setParams,
    editRun,
    editParam,
    saveDataAndRun,
    revertSettings,
    library,
    ...validationRanges,
    changed,
    diffItems,
    staleForValidation: diffItems.length > 0,
    extraChangedCount: dataDiffs.length + (codeChanged ? 1 : 0) + refDiffs.length,
  };
}
