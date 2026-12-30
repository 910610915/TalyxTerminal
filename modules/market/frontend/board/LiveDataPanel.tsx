import { requestPanelBack, usePanelBack } from "@talyx/sdk";
/* Live Market Data panel coordinator: orchestrates Library, Sources, and Get data / Live recording tabs,
   with in-flight locked 4-second polling, sequence-guarded refreshes, and full action error handling. */
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { ModuleContextProvider, ModuleView, TxButton, TxTabs, type Json } from "@talyx/sdk";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import {
  errorText, marketCall, panelCall, readSeries, seriesOf,
  type DatasetRow, type FetchInput, type JobRow, type Library, type Series,
} from "../panel/data";
import { ExportDialog } from "../panel/ExportDialog";
import { ImportDialog } from "../panel/ImportDialog";
import "./dataPanel.css";
import { DataGetTab } from "./DataGetTab";
import { DataLibraryTab } from "./DataLibraryTab";
import { DataSourcesTab } from "./DataSourcesTab";
import type { InitialDownloadSymbol, LiveSourceRow, RecordingRow } from "./dataPanelShared";
import type { DataView, GetTab, Go, Keys } from "./nav";
import { useBoardPoll, useContainerWidth } from "./polling";
import { hasBrokenEnabledSource } from "./sourceHealth";

export type { InitialDownloadSymbol } from "./dataPanelShared";

export const NARROW_DATA_PANEL_MAX = 1149;

export type VisitedDataTabs = Record<DataView, boolean>;

export function initialVisitedTabs(view: DataView): VisitedDataTabs {
  return {
    library: view === "library",
    sources: view === "sources",
    get: view === "get",
  };
}

export function markVisitedTab(prev: VisitedDataTabs, view: DataView): VisitedDataTabs {
  return prev[view] ? prev : { ...prev, [view]: true };
}

export function dataTabVisibility(visited: VisitedDataTabs, view: DataView, tab: DataView): { mounted: boolean; hidden: boolean; active: boolean } {
  const mounted = visited[tab];
  const active = view === tab;
  return { mounted, hidden: !active, active };
}

export function LiveDataPanel({
  view, getTab, go, keys, onBack, initialSourceId, onFailedChange,
  initialDownloadSymbol, onConsumeInitialDownloadSymbol,
}: {
  view: DataView;
  getTab?: GetTab;
  go: Go;
  keys: Keys;
  onBack: () => void;
  initialSourceId?: string | null;
  onFailedChange?: (hasFailed: boolean) => void;
  initialDownloadSymbol?: InitialDownloadSymbol | null;
  onConsumeInitialDownloadSymbol?: () => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const wrapRef = useRef<HTMLDivElement>(null);
  const childEscapeRef = useRef<(() => boolean) | null>(null);
  const containerWidth = useContainerWidth(wrapRef, 1200);
  const narrow = containerWidth > 0 && containerWidth <= NARROW_DATA_PANEL_MAX;
  const compact = containerWidth > 0 && containerWidth < 580;

  const [library, setLibrary] = useState<Library | null>(null);
  const [jobs, setJobs] = useState<JobRow[]>([]);
  const [sources, setSources] = useState<LiveSourceRow[]>([]);
  const [recordings, setRecordings] = useState<RecordingRow[]>([]);
  const [autoUpdate, setAutoUpdate] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [visited, setVisited] = useState<VisitedDataTabs>(() => initialVisitedTabs(view));
  useEffect(() => {
    setVisited(prev => markVisitedTab(prev, view));
  }, [view]);
  const [panelVisible, setPanelVisible] = useState(() => ctx.visible?.get() ?? true);
  const [showImport, setShowImport] = useState(false);
  const [exportTarget, setExportTarget] = useState<{ title: string; series: Series[]; adjustable: boolean } | null>(null);
  const [updateConfirmProps, setUpdateConfirmProps] = useState<Record<string, unknown> | null>(null);
  const [busyUpdate, setBusyUpdate] = useState(false);
  const [busyTestAll, setBusyTestAll] = useState(false);

  const mounted = useRef(true);
  const refreshInFlightRef = useRef(false);
  const refreshReqIdRef = useRef(0);

  usePanelBack(ctx, () => childEscapeRef.current?.() ?? false, "section");
  keys.current = event => {
    if (event.key !== "Escape") return false;
    if (childEscapeRef.current?.()) return true;
    onBack();
    return true;
  };

  useEffect(() => {
    if (!ctx.visible) return;
    setPanelVisible(ctx.visible.get());
    return ctx.visible.watch(visible => setPanelVisible(visible));
  }, [ctx]);

  const refresh = useCallback(async (background = false) => {
    if (background && refreshInFlightRef.current) return;
    refreshInFlightRef.current = true;
    const seq = ++refreshReqIdRef.current;
    try {
      const [libRes, jobsRes, srcRes, recRes, autoRes] = await Promise.all([
        panelCall<Library>(ctx, "library"),
        panelCall<{ jobs: JobRow[] }>(ctx, "jobs"),
        panelCall<{ sources: LiveSourceRow[] }>(ctx, "sources"),
        panelCall<{ recordings: RecordingRow[] }>(ctx, "recordings"),
        panelCall<{ autoUpdate: boolean }>(ctx, "auto_update"),
      ]);
      if (!mounted.current || refreshReqIdRef.current !== seq) return;
      const nextSources = srcRes.sources ?? [];
      setLibrary(libRes);
      setJobs(jobsRes.jobs ?? []);
      setSources(nextSources);
      setRecordings(recRes.recordings ?? []);
      setAutoUpdate(autoRes.autoUpdate !== false);
      setLoadError(null);
      setLoaded(true);
      onFailedChange?.(hasBrokenEnabledSource(nextSources));
    } catch (err) {
      if (!mounted.current || refreshReqIdRef.current !== seq) return;
      setLoadError(errorText(err));
      setLoaded(true);
    } finally {
      if (refreshReqIdRef.current === seq) {
        refreshInFlightRef.current = false;
      }
    }
  }, [ctx, onFailedChange]);

  useEffect(() => {
    mounted.current = true;
    void refresh(false);
    return () => { mounted.current = false; };
  }, [refresh]);

  useBoardPoll(() => { void refresh(true); }, 4000, panelVisible);

  const runUpdateAll = async () => {
    setBusyUpdate(true);
    setActionError(null);
    try {
      const plan = await panelCall<{ requests: (FetchInput & { venue?: string; source?: string })[] }>(ctx, "updates");
      const client = createClient(ctx);
      const batchErrors: string[] = [];
      const paidReqs: Record<string, unknown>[] = [];
      const paidSources = new Set<string>();
      const sourceLabelById = new Map(sources.map(s => [s.source.sourceId, t(s.source.name)]));
      for (const rawReq of plan.requests ?? []) {
        const { venue: _v, source: rawSrc, ...req } = rawReq;
        try {
          const est = await client.estimate_fetch({
            ...req,
            includeCost: false,
          } as unknown as Parameters<typeof client.estimate_fetch>[0]);
          if (est.paidRequired) {
            paidReqs.push(req as unknown as Record<string, unknown>);
            for (const sid of est.paidSources ?? []) paidSources.add(sourceLabelById.get(sid) ?? sid);
            if (rawSrc) paidSources.add(sourceLabelById.get(rawSrc) ?? rawSrc);
            continue;
          }
          await client.fetch({ ...req, billing: "free" } as FetchInput);
        } catch (err) {
          const code = err && typeof err === "object" && "code" in err ? String((err as { code?: unknown }).code) : "";
          if (code === "payment_required") {
            paidReqs.push(req as unknown as Record<string, unknown>);
            if (rawSrc) paidSources.add(sourceLabelById.get(rawSrc) ?? rawSrc);
          } else {
            batchErrors.push(errorText(err));
          }
        }
      }
      if (paidReqs.length > 0) {
        setUpdateConfirmProps({
          requests: paidReqs,
          ...(paidSources.size > 0 ? { paidSources: [...paidSources] } : {}),
        });
      }
      if (batchErrors.length > 0) {
        const unique = [...new Set(batchErrors)];
        setActionError(unique.length === 1 ? unique[0]! : `${unique[0]} (+${unique.length - 1})`);
      }
      await refresh(false);
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusyUpdate(false);
    }
  };

  const runTestAll = async () => {
    setBusyTestAll(true);
    setActionError(null);
    try {
      await marketCall(ctx, "write_source", { operation: { op: "test_all" } });
      await refresh(false);
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      setBusyTestAll(false);
    }
  };

  const openExport = async (ds: DatasetRow) => {
    if (!library) return;
    setActionError(null);
    try {
      const rows = await readSeries(ctx, { dataset: ds.id });
      const names = Object.fromEntries(sources.map(s => [s.source.sourceId, t(s.source.name)]));
      const built = seriesOf(rows, library, names, new Set());
      const titlePart = ds.kind === "derived_value" && ds.provider && ds.key
        ? `${ds.provider}-${ds.key}-${ds.timeframe || ""}`
        : `${ds.dataset}-${ds.kind}-${ds.timeframe || ""}`;
      setExportTarget({
        title: titlePart,
        series: built,
        adjustable: ds.kind === "ohlcv" && ["CN", "US", "HK", "TW"].includes(ds.dataset),
      });
    } catch (err) {
      setActionError(errorText(err));
    }
  };

  return <>
    <header className="mkb-top">
      <div className="mkb-areas">
        <TxTabs value={view} onChange={next => { setActionError(null); go({ area: "data", data: next }); }}
          options={[
            { value: "library", label: t("Library") },
            { value: "sources", label: t("Sources") },
            { value: "get", label: t("Get data") },
          ]} />
      </div>
      <div className="mkb-top-end mkb-dp-end">
        {view === "sources" ? (
          <TxButton size="sm" variant="quiet" loading={busyTestAll} disabled={busyTestAll} onClick={() => void runTestAll()}>
            <span>{t("Test all")}</span>
          </TxButton>
        ) : <>
          {!autoUpdate && view === "library" && (
            <TxButton size="sm" variant="quiet" loading={busyUpdate} disabled={busyUpdate} onClick={() => void runUpdateAll()}>
              <span>{t("Update all")}</span>
            </TxButton>
          )}
          <TxButton size="sm" variant="quiet" onClick={() => setShowImport(true)}><span>{t("Import")}</span></TxButton>
        </>}
        <TxButton size="sm" variant="quiet" onClick={() => requestPanelBack(ctx) || onBack()}><span>{t("Back")}</span></TxButton>
      </div>
    </header>
    {actionError && <div className="mkb-err-bar">
      <span title={actionError}>{actionError}</span>
      <TxButton size="sm" variant="quiet" onClick={() => setActionError(null)}><span>{t.c("action", "Close")}</span></TxButton>
    </div>}
    <div className="mkb-dp-wrap" ref={wrapRef}>
      {dataTabVisibility(visited, view, "library").mounted && (
        <div className="mkb-dp-tab" hidden={dataTabVisibility(visited, view, "library").hidden}>
          <DataLibraryTab library={library} loaded={loaded} loadError={loadError} jobs={jobs} recordings={recordings}
            sources={sources} autoUpdate={autoUpdate} narrow={narrow} active={dataTabVisibility(visited, view, "library").active}
            onOpenGet={() => go({ area: "data", data: "get" })} onRefresh={() => void refresh(false)}
            onExport={ds => void openExport(ds)} onUpdateAll={() => void runUpdateAll()} busyUpdate={busyUpdate}
            onEscapeRef={childEscapeRef} />
        </div>
      )}
      {dataTabVisibility(visited, view, "sources").mounted && (
        <div className="mkb-dp-tab" hidden={dataTabVisibility(visited, view, "sources").hidden}>
          <DataSourcesTab sources={sources} loaded={loaded} loadError={loadError} initialSourceId={initialSourceId}
            narrow={narrow} compact={compact} active={dataTabVisibility(visited, view, "sources").active}
            onRefresh={() => void refresh(false)} onEscapeRef={childEscapeRef} />
        </div>
      )}
      {dataTabVisibility(visited, view, "get").mounted && (
        <div className="mkb-dp-tab" hidden={dataTabVisibility(visited, view, "get").hidden}>
          <DataGetTab
            recordings={recordings}
            sources={sources}
            jobs={jobs}
            active={dataTabVisibility(visited, view, "get").active}
            initialMode={getTab === "live" ? "record" : "history"}
            onModeChange={nextMode => go({ getTab: nextMode === "record" ? "live" : "history" })}
            initialDownloadSymbol={initialDownloadSymbol}
            onConsumeInitialDownloadSymbol={onConsumeInitialDownloadSymbol}
            onViewLibrary={() => go({ area: "data", data: "library" })}
            onRefresh={() => void refresh(false)}
          />
        </div>
      )}
    </div>
    {showImport && <ImportDialog onClose={() => setShowImport(false)} onImported={() => { void refresh(false); }} />}
    {exportTarget && <ExportDialog title={exportTarget.title} series={exportTarget.series} adjustable={exportTarget.adjustable} onClose={() => setExportTarget(null)} />}
    {updateConfirmProps && (
      <ModuleView
        id="market.fetch_confirm"
        props={updateConfirmProps as Json}
        on={{
          completed: () => {
            setUpdateConfirmProps(null);
            void refresh(false);
          },
          cancelled: () => {
            setUpdateConfirmProps(null);
          },
          failed: () => {
            setUpdateConfirmProps(null);
          },
        }}
      />
    )}
  </>;
}
