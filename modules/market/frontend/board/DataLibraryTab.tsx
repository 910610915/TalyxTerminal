/* Market Data panel · Library tab: local dataset overview, dynamic year axis, real recording size,
   single-dataset deletion via DeleteData contract, active/failed jobs with retry_failed, and detail drawer. */
import { MarketPanel } from "../panel/MarketPanel";
import { marketPanelStyles } from "../panel/styles";
import { useContext, useEffect, useMemo, useState, type MutableRefObject } from "react";
import {
  ModuleContextProvider, ModuleView, TxButton, TxDialog, TxEmpty, TxIcon, TxIconButton,
  TxInput, TxPopover, TxSearch, TxSelect, type Json,
} from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import {
  errorText, formatBytes, libraryRows, listOf, marketCall, panelCall, readSeries, tasksOf,
  type DatasetRow, type DeleteKinds, type FetchInput, type FetchKind, type JobRow, type Library,
  type SampleInstrumentRow, type SeriesPage,
} from "../panel/data";
import {
  buildChartObjectId, canSwitchDatasetSource, computeLibraryYearAxis, controlDownloadJob, datasetEligibleSources,
  datasetKindLabel, marketLabel, sourceRoleLabel,
  type LiveSourceRow, type RecordingRow,
} from "./dataPanelShared";
import { DownloadJobCard } from "./DownloadJobCard";
import { compact, num } from "./format";
import { QuoteTable, type Column, type Group } from "./QuoteTable";

interface LibEntry {
  id: string;
  venue: string;
  kindLabel: string;
  instruments: number;
  rows: number;
  bytes: number;
  first: string;
  last: string;
  gaps: number;
  source: string;
  priceBasis: string;
  sampleInstrumentId?: string;
  recording?: RecordingRow;
  dataset?: DatasetRow;
}

const MARKET_VENUES = new Set(["CN", "US", "HK", "TW", "FX"]);

function buildDeleteDatasetOp(entry: LibEntry): Extract<ContractTypes["write_data"]["input"]["operation"], { op: "delete" }> | null {
  const ds = entry.dataset;
  if (!ds) return null;
  if (ds.importId) {
    return { op: "delete", importId: ds.importId };
  }
  if (ds.kind === "derived_value" && ds.provider && ds.key) {
    return {
      op: "delete",
      kinds: listOf<DeleteKinds>([{
        kind: "derived_value",
        provider: ds.provider,
        key: ds.key,
        ...(ds.timeframe ? { timeframe: ds.timeframe } : {}),
      }], 1, 20),
    };
  }
  const kindRef = ds.kind === "ohlcv"
    ? {
        kind: "bars" as const,
        ...(ds.timeframe ? { timeframe: ds.timeframe } : {}),
        ...(entry.priceBasis && entry.priceBasis !== "last" ? { priceBasis: entry.priceBasis as "last" | "mark" | "index" | "premium" } : {}),
      }
    : {
        kind: ds.kind as DeleteKinds[number]["kind"],
        ...(ds.timeframe ? { timeframe: ds.timeframe } : {}),
      };
  const isMarketScope = MARKET_VENUES.has(ds.dataset) || ds.dataset.toLowerCase().startsWith("mt5:");
  return {
    op: "delete",
    ...(isMarketScope ? { market: ds.dataset } : { venue: ds.dataset }),
    kinds: listOf<DeleteKinds>([kindRef as DeleteKinds[number]], 1, 20),
  };
}

const MAX_SYMBOLS_PER_FETCH = 10_000;

/** Build the Chart openTarget objectId for a Library dataset entry (preserving timeframe, priceBasis, and importId). */
export function buildLibraryChartObjectId(
  entry: {
    venue: string;
    priceBasis: string;
    sampleInstrumentId?: string;
    dataset?: Pick<DatasetRow, "kind" | "timeframe" | "importId">;
  },
  allEntries: ReadonlyArray<{
    venue: string;
    priceBasis: string;
    dataset?: Pick<DatasetRow, "kind" | "timeframe" | "importId">;
  }>,
  picked?: Pick<SampleInstrumentRow, "instrumentId" | "timeframe"> | null,
): string | null {
  const instrumentId = picked?.instrumentId ?? entry.sampleInstrumentId;
  if (!instrumentId) return null;
  const hasAltBasis = entry.dataset != null && allEntries.some(
    other => other.dataset != null
      && other.venue === entry.venue
      && other.dataset.kind === entry.dataset!.kind
      && other.dataset.timeframe === entry.dataset!.timeframe
      && other.priceBasis !== "last",
  );
  const basisArg = entry.priceBasis !== "last" || hasAltBasis ? entry.priceBasis : undefined;
  const timeframe = picked?.timeframe ?? entry.dataset?.timeframe ?? undefined;
  const importId = entry.dataset?.importId ?? undefined;
  return buildChartObjectId(instrumentId, { timeframe, priceBasis: basisArg, importId });
}

/** Build 1 or more replaceSource=true fetch requests, safely chunking datasets with >10,000 stored symbols. */
export function buildReplaceSourceRequests(
  entry: Pick<LibEntry, "dataset" | "priceBasis" | "first">,
  sourceId: string,
  startDate: string,
  storedSymbols?: readonly string[],
): FetchInput[] {
  const uniqueSymbols = storedSymbols ? [...new Set(storedSymbols.filter(Boolean))] : [];
  if (uniqueSymbols.length > MAX_SYMBOLS_PER_FETCH) {
    const out: FetchInput[] = [];
    for (let i = 0; i < uniqueSymbols.length; i += MAX_SYMBOLS_PER_FETCH) {
      const req = buildReplaceSourceRequest(entry, sourceId, startDate, uniqueSymbols.slice(i, i + MAX_SYMBOLS_PER_FETCH));
      if (req) out.push(req);
    }
    return out;
  }
  const single = buildReplaceSourceRequest(entry, sourceId, startDate, uniqueSymbols);
  return single ? [single] : [];
}

export function buildReplaceSourceRequest(
  entry: Pick<LibEntry, "dataset" | "priceBasis" | "first">,
  sourceId: string,
  startDate: string,
  storedSymbols?: readonly string[],
): FetchInput | null {
  const ds = entry.dataset;
  if (!ds || ds.importId || ds.kind === "derived_value") return null;
  const kindRef: FetchKind = ds.kind === "ohlcv"
    ? {
        kind: "bars",
        ...(ds.timeframe ? { timeframe: ds.timeframe } : {}),
        ...(entry.priceBasis && entry.priceBasis !== "last"
          ? { priceBasis: entry.priceBasis as "last" | "mark" | "index" | "premium" }
          : {}),
      }
    : {
        kind: ds.kind,
        ...(ds.timeframe ? { timeframe: ds.timeframe } : {}),
      };
  const uniqueSymbols = storedSymbols ? [...new Set(storedSymbols.filter(Boolean))] : [];
  if (uniqueSymbols.length > 0) {
    return {
      symbols: [uniqueSymbols[0]!, ...uniqueSymbols.slice(1)],
      data: listOf<NonNullable<FetchInput["data"]>>([kindRef], 1, 20),
      source: sourceId,
      replaceSource: true,
      start: startDate.trim() || null,
    };
  }
  const isMarketScope = MARKET_VENUES.has(ds.dataset) || ds.dataset.toLowerCase().startsWith("mt5:");
  const marketTarget = isMarketScope ? ds.dataset : `crypto:${ds.dataset.toLowerCase()}`;
  return {
    market: marketTarget,
    data: listOf<NonNullable<FetchInput["data"]>>([kindRef], 1, 20),
    source: sourceId,
    replaceSource: true,
    start: startDate.trim() || null,
  };
}

export function DataLibraryTab({
  library, loaded, loadError, jobs, recordings, sources, autoUpdate, narrow, active = true,
  onOpenGet, onRefresh, onExport, onUpdateAll, busyUpdate, onEscapeRef,
}: {
  library: Library | null;
  loaded: boolean;
  loadError: string | null;
  jobs: JobRow[];
  recordings: RecordingRow[];
  sources: LiveSourceRow[];
  autoUpdate: boolean;
  narrow: boolean;
  active?: boolean;
  onOpenGet: () => void;
  onRefresh: () => void;
  onExport: (entry: DatasetRow) => void;
  onUpdateAll: () => void;
  busyUpdate: boolean;
  onEscapeRef: MutableRefObject<(() => boolean) | null>;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [manage, setManage] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [axisWidth, setAxisWidth] = useState(188);
  const [axisEl, setAxisEl] = useState<HTMLDivElement | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<LibEntry | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [switchEntry, setSwitchEntry] = useState<LibEntry | null>(null);
  const [switchSourceId, setSwitchSourceId] = useState("");
  const [switchStart, setSwitchStart] = useState("");
  const [switching, setSwitching] = useState(false);
  const [fetchConfirmProps, setFetchConfirmProps] = useState<Record<string, unknown> | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState("");
  const [remoteInstruments, setRemoteInstruments] = useState<SampleInstrumentRow[] | null>(null);
  const [pickerLoading, setPickerLoading] = useState(false);

  useEffect(() => {
    if (narrow) setDrawerOpen(false);
  }, [narrow]);

  useEffect(() => {
    if (!axisEl || typeof ResizeObserver === "undefined") return;
    const sync = () => {
      const w = Math.floor(axisEl.getBoundingClientRect().width);
      if (w > 0) setAxisWidth(prev => (Math.abs(prev - w) >= 4 ? w : prev));
    };
    sync();
    const ro = new ResizeObserver(sync);
    ro.observe(axisEl);
    return () => { ro.disconnect(); };
  }, [axisEl]);

  useEffect(() => {
    if (!active) return;
    onEscapeRef.current = () => {
      if (pickerOpen) {
        setPickerOpen(false);
        return true;
      }
      if (switchEntry && !switching) {
        setSwitchEntry(null);
        return true;
      }
      if (confirmDelete) {
        setConfirmDelete(null);
        return true;
      }
      if (manage) { setManage(false); return true; }
      if (narrow && drawerOpen) {
        setDrawerOpen(false);
        return true;
      }
      return false;
    };
    return () => { onEscapeRef.current = null; };
  }, [active, narrow, drawerOpen, confirmDelete, switchEntry, switching, pickerOpen, onEscapeRef]);

  const sourceNames = useMemo(
    () => Object.fromEntries(sources.map(s => [s.source.sourceId, t(s.source.name)])),
    [sources],
  );

  const entries = useMemo<LibEntry[]>(() => {
    const list: LibEntry[] = [];
    for (const ds of library?.datasets ?? []) {
      list.push({
        id: ds.id,
        venue: ds.dataset,
        kindLabel: datasetKindLabel(ds.kind, ds.timeframe, ds.priceBasis, {
          provider: ds.provider,
          key: ds.key,
          metricLabel: ds.metricLabel,
          capability: ds.capability,
        }),
        instruments: ds.instruments,
        rows: ds.rows,
        bytes: ds.bytes,
        first: (ds.first || "").slice(0, 10),
        last: (ds.last || "").slice(0, 10),
        gaps: ds.fillableGaps,
        source: ds.sources.map(id => sourceNames[id] ?? marketLabel(id)).join(", ") || "—",
        priceBasis: ds.priceBasis || "last",
        sampleInstrumentId: ds.sampleInstrumentId ?? undefined,
        dataset: ds,
      });
    }
    for (const rec of recordings) {
      list.push({
        id: `rec:${rec.id}`,
        venue: rec.venue,
        kindLabel: `${datasetKindLabel(rec.kind, null)} · ${rec.symbol}`,
        instruments: rec.scope === "exchange" ? (rec.symbolsCount ?? 0) : 1,
        rows: rec.rows,
        bytes: rec.bytes ?? 0,
        first: (rec.createdAt || "").slice(0, 10),
        last: rec.active ? t("Recording") : (rec.lastAt || "").slice(0, 10) || "—",
        gaps: rec.gaps ?? 0,
        source: t("Live"),
        priceBasis: "last",
        sampleInstrumentId: rec.instrumentId ?? undefined,
        recording: rec,
      });
    }
    return list;
  }, [library, recordings, sourceNames]);

  const yearAxis = useMemo(() => computeLibraryYearAxis(entries, undefined, axisWidth), [entries, axisWidth]);

  const groups = useMemo<Group<LibEntry>[]>(() => {
    const byVenue = new Map<string, LibEntry[]>();
    for (const entry of entries) {
      const label = marketLabel(entry.venue);
      const list = byVenue.get(label) ?? [];
      list.push(entry);
      byVenue.set(label, list);
    }
    return [...byVenue.entries()].map(([name, rows]) => ({ name, note: "", rows }));
  }, [entries]);

  const chosen = entries.find(e => e.id === selectedId) ?? (!narrow ? entries[0] ?? null : null);
  const showSide = !narrow || (drawerOpen && Boolean(chosen));
  const inplaceDetail = narrow && showSide;
  const activeTasks = useMemo(() => tasksOf(jobs).filter(task => task.state !== "done" && task.state !== "cancelled"), [jobs]);

  const importInstruments = useMemo<SampleInstrumentRow[]>(
    () => (chosen?.dataset?.importId ? (chosen.dataset.sampleInstruments ?? []) : []),
    [chosen],
  );
  const pickerDatasetId = chosen?.dataset?.id ?? null;
  const pickerTruncated = Boolean(chosen?.dataset?.sampleInstrumentsTruncated);
  const isMultiSymbolImport = Boolean(chosen?.dataset?.importId)
    && (importInstruments.length > 1 || pickerTruncated || (importInstruments.length === 0 && (chosen?.instruments ?? 0) > 1));
  const needsRemotePickerSearch = pickerOpen && Boolean(pickerDatasetId) && isMultiSymbolImport
    && (importInstruments.length === 0 || (pickerTruncated && pickerQuery.trim().length > 0));

  useEffect(() => {
    setPickerOpen(false);
    setPickerQuery("");
    setRemoteInstruments(null);
    setPickerLoading(false);
  }, [chosen?.id]);

  useEffect(() => {
    if (!pickerOpen) {
      setPickerQuery("");
      setRemoteInstruments(null);
      setPickerLoading(false);
    }
  }, [pickerOpen]);

  useEffect(() => {
    if (!needsRemotePickerSearch || !pickerDatasetId) {
      setRemoteInstruments(null);
      setPickerLoading(false);
      return;
    }
    const controller = new AbortController();
    const trimmed = pickerQuery.trim();
    setPickerLoading(true);
    const timer = setTimeout(() => {
      panelCall<SeriesPage>(ctx, "library", { dataset: pickerDatasetId, query: trimmed, offset: 0 }, controller.signal)
        .then(page => {
          if (controller.signal.aborted) return;
          const seen = new Set<string>();
          const items: SampleInstrumentRow[] = [];
          for (const row of libraryRows(page)) {
            if ((row.capability ?? "ohlcv") !== "ohlcv") continue;
            const key = `${row.instrumentId}:${row.timeframe ?? ""}`;
            if (seen.has(key)) continue;
            seen.add(key);
            items.push({
              instrumentId: row.instrumentId,
              symbol: row.symbol,
              displaySymbol: row.symbol,
              timeframe: row.timeframe,
            });
            if (items.length >= 200) break;
          }
          setRemoteInstruments(items);
          setPickerLoading(false);
        })
        .catch(err => {
          if (err instanceof DOMException && err.name === "AbortError") return;
          setPickerLoading(false);
          setProblem(errorText(err));
        });
    }, trimmed ? 120 : 0);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [ctx, needsRemotePickerSearch, pickerDatasetId, pickerQuery]);

  const visiblePickerInstruments = useMemo<SampleInstrumentRow[]>(() => {
    if (needsRemotePickerSearch) return remoteInstruments ?? [];
    const q = pickerQuery.trim().toLowerCase();
    if (!q) return importInstruments;
    return importInstruments.filter(
      item => item.symbol.toLowerCase().includes(q) || item.displaySymbol.toLowerCase().includes(q),
    );
  }, [needsRemotePickerSearch, remoteInstruments, importInstruments, pickerQuery]);

  const hasMixedPickerTimeframes = useMemo(() => {
    const tfs = new Set(visiblePickerInstruments.map(item => item.timeframe).filter(Boolean));
    return tfs.size > 1;
  }, [visiblePickerInstruments]);

  const openInChart = (entry: LibEntry, picked?: Pick<SampleInstrumentRow, "instrumentId" | "timeframe"> | null) => {
    const objectId = buildLibraryChartObjectId(entry, entries, picked);
    if (!objectId) return;
    void ctx.platform.panels.openTarget({
      module: "chart",
      panelType: "main",
      objectId,
    });
  };

  const stopRecording = async (recId: string) => {
    setProblem(null);
    try {
      await panelCall(ctx, "stop_recording", { id: recId });
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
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

  const canSwitchChosen = useMemo(
    () => canSwitchDatasetSource(chosen?.dataset),
    [chosen],
  );

  const openSwitchSource = (entry: LibEntry) => {
    if (!entry.dataset || !canSwitchDatasetSource(entry.dataset)) return;
    const candidates = datasetEligibleSources(entry.dataset);
    if (candidates.length === 0) return;
    const currentIds = new Set(entry.dataset.sources);
    const preferredAlt = candidates.find(c => !currentIds.has(c.sourceId)) ?? candidates[0]!;
    setSwitchEntry(entry);
    setSwitchSourceId(preferredAlt.sourceId);
    setSwitchStart(entry.first || "");
    setProblem(null);
  };

  const submitSwitchSource = async () => {
    if (!switchEntry?.dataset || !switchSourceId) return;
    setSwitching(true);
    setProblem(null);
    try {
      const series = await readSeries(ctx, { dataset: switchEntry.dataset.id });
      const matching = series.filter(row => !switchEntry.priceBasis || row.priceBasis === switchEntry.priceBasis);
      const storedSymbols = (matching.length > 0 ? matching : series).map(row => row.instrumentId);
      const reqs = buildReplaceSourceRequests(switchEntry, switchSourceId, switchStart, storedSymbols);
      if (reqs.length === 0) return;
      const client = createClient(ctx);
      const firstEst = await client.estimate_fetch({
        ...reqs[0]!,
        includeCost: false,
      } as ContractTypes["estimate_fetch"]["input"]);
      if (firstEst.paidRequired) {
        const chosenSrc = sources.find(s => s.source.sourceId === switchSourceId);
        const paidLabels = (firstEst.paidSources ?? []).map(id => sourceNames[id] ?? id);
        setSwitchEntry(null);
        setFetchConfirmProps({
          ...(reqs.length === 1
            ? { request: reqs[0] as unknown as Record<string, unknown> }
            : { requests: reqs as unknown as Record<string, unknown>[] }),
          sourceId: switchSourceId,
          paidSources: paidLabels.length > 0 ? paidLabels : (chosenSrc ? [t(chosenSrc.source.name)] : [switchSourceId]),
        });
        return;
      }
      // Submit free re-fetch asynchronously so the modal closes immediately and progress appears in "Getting now".
      for (const req of reqs) {
        await client.fetch({ ...req, billing: "free" } as FetchInput);
      }
      setSwitchEntry(null);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setSwitching(false);
    }
  };

  const deleteDataset = async (entry: LibEntry) => {
    const operation = buildDeleteDatasetOp(entry);
    if (!operation) return;
    setDeleting(true);
    setProblem(null);
    try {
      await marketCall(ctx, "write_data", { operation });
      setConfirmDelete(null);
      if (selectedId === entry.id) setSelectedId(null);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setDeleting(false);
    }
  };

  const columns: Column<LibEntry>[] = [
    { key: "kind", label: t("Kind"), w: 0, cell: r => r.kindLabel, cls: "k" },
    { key: "instruments", label: t("Instruments"), w: 84, numeric: true, cell: r => num(r.instruments, 0), cls: "q" },
    ...(narrow ? [] : [{
      key: "cv",
      label: (
        <div className="mkb-dp-axis" ref={setAxisEl}>
          {yearAxis.tickItems.map(item => (
            <span key={item.year} data-edge={item.edge} style={{ left: `${item.pct}%` }}>{item.year}</span>
          ))}
        </div>
      ),
      w: 220,
      thCls: "cv",
      cell: (r: LibEntry) => {
        if (!r.first || !r.last || r.recording) return <div className="mkb-dp-cov"><i style={{ left: "96%", width: "4%" }} /></div>;
        const a = yearAxis.pctOf(r.first), b = Math.max(a + 1, yearAxis.pctOf(r.last));
        return <div className="mkb-dp-cov"><i style={{ left: `${a.toFixed(1)}%`, width: `${(b - a).toFixed(1)}%` }} /></div>;
      },
      cls: "cv",
    }]),
    { key: "from", label: t("From"), w: 92, numeric: true, cell: r => r.first || "—", cls: "q" },
    { key: "to", label: t("To"), w: 92, numeric: true, cell: r => r.last || "—", cls: r => r.recording?.active ? "rec" : "q" },
    { key: "gaps", label: t("Gaps"), w: 56, numeric: true, cell: r => r.gaps || "–", cls: r => r.gaps ? "gap" : "q3" },
    { key: "source", label: t("Source"), w: 108, cell: r => r.source, cls: "txt", thCls: "txt" },
    { key: "size", label: t("Size"), w: 84, numeric: true, cell: r => r.bytes ? formatBytes(r.bytes) : "—", cls: "q" },
  ];

  const renderBody = () => {
    if (!loaded && !library) {
      return <div className="mkb-dp-loading"><TxEmpty title={t("Reading the local library")} /></div>;
    }
    if (loadError && !library) {
      return <div className="mkb-dp-loading">
        <TxEmpty title={t("Couldn't load")} text={loadError}
          action={<TxButton size="sm" onClick={onRefresh}><span>{t("Retry")}</span></TxButton>} />
      </div>;
    }
    if (entries.length === 0) {
      return <div className="mkb-scroll">
        <TxEmpty title={t("No local data yet")}
          action={<TxButton size="sm" variant="primary" onClick={onOpenGet}><span>{t("Get data")}</span></TxButton>} />
      </div>;
    }
    return <div className="mkb-scroll">
      <QuoteTable className="mkb-dp-lib" columns={columns} groups={groups} rowKey={r => r.id} width={null}
        selected={chosen?.id ?? null}
        onPick={r => { setSelectedId(r.id); if (narrow) setDrawerOpen(true); }}
        sort={null} onSort={() => undefined} />
    </div>;
  };

  if (manage) return <div style={{display:"flex",flexDirection:"column",height:"100%"}}>
    <div><TxButton size="sm" onClick={() => setManage(false)}>{t("Back")}</TxButton></div>
    <style>{marketPanelStyles}</style><MarketPanel />
  </div>;
  return <div className="mkb-dp">
    <div className="mkb-dp-main" hidden={inplaceDetail}>
      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
      <div><TxButton size="sm" onClick={() => setManage(true)}>{t("Manage instruments")}</TxButton></div>
      {renderBody()}
    </div>
    {showSide && <aside className="mkb-dp-side" data-inplace={inplaceDetail ? "true" : undefined} data-empty={!chosen && activeTasks.length === 0 ? "" : undefined}>
      {activeTasks.length > 0 && <div className="mkb-dp-jobs">
        <h3>{t("Getting now")}</h3>
        {activeTasks.map(task => (
          <DownloadJobCard key={task.id} task={task} onControl={(op, id, billing) => void controlJob(op, id, billing)} />
        ))}
      </div>}
      {!autoUpdate && <div className="mkb-dp-jobs">
        <div className="l1">
          <span className="q3t">{t("Auto-update is off")}</span>
          <TxButton size="sm" variant="primary" disabled={busyUpdate} onClick={onUpdateAll}>
            <span>{t("Fill gaps")}</span>
          </TxButton>
        </div>
      </div>}
      {chosen ? <>
        <div className="mkb-f-head">
          {inplaceDetail && <TxIconButton size="sm" icon="arrow-left" label={t("Close detail")} onClick={() => setDrawerOpen(false)} />}
          <h2>{marketLabel(chosen.venue)} · {chosen.kindLabel}</h2>
          <span className="where" />
          {chosen.recording?.active && <TxButton size="sm" variant="quiet" onClick={() => void stopRecording(chosen.recording!.id)}>
            <span>{t("Stop recording")}</span>
          </TxButton>}
          {chosen.sampleInstrumentId && (!chosen.dataset?.importId || (chosen.dataset.capability ?? "ohlcv") === "ohlcv") && (
            isMultiSymbolImport ? (
              <TxPopover
                open={pickerOpen}
                onOpenChange={setPickerOpen}
                align="end"
                flush
                label={t("Select an instrument")}
                className="mkb-dp-sym-pop"
                trigger={
                  <TxButton size="sm" variant="quiet">
                    <TxIcon name="line-chart" />
                    <span>{t("Open in Chart")}</span>
                    <TxIcon name="chevron-down" />
                  </TxButton>
                }
              >
                {(importInstruments.length > 8 || pickerTruncated || importInstruments.length === 0) && (
                  <div className="mkb-dp-sym-search">
                    <TxSearch
                      value={pickerQuery}
                      onValueChange={setPickerQuery}
                      placeholder={t("Search symbols…")}
                      autoFocus
                    />
                  </div>
                )}
                <div className="tx-popover-scroll mkb-dp-sym-list">
                  {pickerLoading ? (
                    <div className="mkb-dp-sym-empty">{t("Loading…")}</div>
                  ) : visiblePickerInstruments.length === 0 ? (
                    <div className="mkb-dp-sym-empty">{t("No matches")}</div>
                  ) : (
                    visiblePickerInstruments.map(item => (
                      <TxButton
                        key={`${item.instrumentId}:${item.timeframe ?? ""}`}
                        size="sm"
                        variant="quiet"
                        className="mkb-dp-sym-item"
                        onClick={() => {
                          setPickerOpen(false);
                          openInChart(chosen, item);
                        }}
                      >
                        <span className="mkb-dp-sym-code">{item.displaySymbol || item.symbol}</span>
                        {hasMixedPickerTimeframes && item.timeframe && (
                          <span className="mkb-dp-sym-tf">{item.timeframe}</span>
                        )}
                      </TxButton>
                    ))
                  )}
                  {pickerTruncated && !pickerQuery.trim() && !pickerLoading && (
                    <div className="mkb-dp-sym-more">
                      {t("and {count} more", { count: Math.max(0, chosen.instruments - visiblePickerInstruments.length) })}
                    </div>
                  )}
                </div>
              </TxPopover>
            ) : (
              <TxButton size="sm" variant="quiet" onClick={() => openInChart(chosen)}>
                <TxIcon name="line-chart" /><span>{t("Open in Chart")}</span>
              </TxButton>
            )
          )}
        </div>
        <div className="mkb-f-body">
          <div className="mkb-f-stats mkb-dp-stats">
            <div><span>{t("Instruments")}</span><span className="mkb-num">{num(chosen.instruments, 0)}</span></div>
            <div><span>{t("Rows")}</span><span className="mkb-num">{compact(chosen.rows)}</span></div>
            <div><span>{t("Size")}</span><span className="mkb-num">{chosen.bytes ? formatBytes(chosen.bytes) : "—"}</span></div>
            <div><span>{t("From")}</span><span className="mkb-num">{chosen.first || "—"}</span></div>
            <div><span>{t("To")}</span><span className="mkb-num">{chosen.last || "—"}</span></div>
            <div><span>{t("Source")}</span><span title={chosen.source}>{chosen.source}</span></div>
          </div>
          {chosen.recording?.error && <div className="mkb-dp-fail"><span className="mkb-fixing">{t("Failed")}</span><p>{chosen.recording.error}</p></div>}
          {chosen.dataset && <div className="mkb-f-sec">
            <div className="mkb-dp-acts">
              <TxButton size="sm" onClick={() => onExport(chosen.dataset!)}><span>{t("Export")}</span></TxButton>
              {canSwitchChosen && (
                <TxButton size="sm" variant="quiet" onClick={() => openSwitchSource(chosen)}>
                  <span>{t("Switch source & re-fetch")}</span>
                </TxButton>
              )}
              <TxButton size="sm" variant="quiet" onClick={() => setConfirmDelete(chosen)}><span>{t("Delete dataset")}</span></TxButton>
            </div>
          </div>}
        </div>
      </> : <div className="mkb-f-body"><TxEmpty title={t("Select a dataset")} /></div>}
    </aside>}

    <TxDialog
      open={Boolean(confirmDelete)}
      onOpenChange={next => { if (!next && !deleting) setConfirmDelete(null); }}
      title={t("Delete local dataset")}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" disabled={deleting} onClick={() => setConfirmDelete(null)}><span>{t("Cancel")}</span></TxButton>
        <TxButton size="sm" variant="primary" loading={deleting} disabled={deleting} onClick={() => { if (confirmDelete) void deleteDataset(confirmDelete); }}>
          <span>{t("Delete")}</span>
        </TxButton>
      </>}
    >
      {confirmDelete && (
        <p className="mkb-w-confirm">
          {t("Delete local data for \"{name}\" ({count} instruments, {size})? This removes stored files from disk and can be re-downloaded later.", {
            name: `${marketLabel(confirmDelete.venue)} · ${confirmDelete.kindLabel}`,
            count: num(confirmDelete.instruments, 0),
            size: confirmDelete.bytes ? formatBytes(confirmDelete.bytes) : "0 KB",
          })}
        </p>
      )}
    </TxDialog>
    <TxDialog
      open={Boolean(switchEntry)}
      onOpenChange={next => { if (!next && !switching) setSwitchEntry(null); }}
      title={t("Switch source & re-fetch")}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" disabled={switching} onClick={() => setSwitchEntry(null)}>
          <span>{t("Cancel")}</span>
        </TxButton>
        <TxButton size="sm" variant="primary" loading={switching} disabled={switching || !switchSourceId} onClick={() => void submitSwitchSource()}>
          <span>{t("Replace & re-fetch")}</span>
        </TxButton>
      </>}
    >
      {switchEntry && switchEntry.dataset && (
        <div className="mkb-dp-confirm-body">
          <div className="mkb-dp-cfg-field">
            <label className="mkb-dp-cfg-label" htmlFor="mkb-lib-switch-src">{t("Target source")}</label>
            <TxSelect
              id="mkb-lib-switch-src"
              aria-label={t("Target source")}
              value={switchSourceId}
              disabled={switching}
              onChange={e => setSwitchSourceId(e.target.value)}
            >
              {datasetEligibleSources(switchEntry.dataset).map(src => {
                const isCurrent = switchEntry.dataset!.sources.includes(src.sourceId);
                const meta = [
                  sourceRoleLabel(src.role),
                  src.usageBilled ? t("Usage-billed") : "",
                  isCurrent ? t("Current") : "",
                ].filter(Boolean).join(" · ");
                return (
                  <option key={src.sourceId} value={src.sourceId}>
                    {`${t(src.name)} (${meta})`}
                  </option>
                );
              })}
            </TxSelect>
          </div>
          <div className="mkb-dp-cfg-field">
            <label className="mkb-dp-cfg-label" htmlFor="mkb-lib-switch-start">{t("From (optional)")}</label>
            <TxInput
              id="mkb-lib-switch-start"
              type="date"
              className="mkb-num"
              disabled={switching}
              value={switchStart}
              onChange={e => setSwitchStart(e.target.value)}
            />
          </div>
          <p className="mkb-w-confirm">
            {t("Replaces stored data for \"{name}\" with data from the selected source.", {
              name: `${marketLabel(switchEntry.venue)} · ${switchEntry.kindLabel}`,
            })}
          </p>
        </div>
      )}
    </TxDialog>

    {fetchConfirmProps && (
      <ModuleView
        context={ctx}
        id="market.fetch_confirm"
        props={fetchConfirmProps as Json}
        on={{
          completed: () => {
            setFetchConfirmProps(null);
            onRefresh();
          },
          cancelled: () => setFetchConfirmProps(null),
          failed: payload => {
            const msg = payload && typeof payload === "object" && "message" in payload
              ? String((payload as { message?: unknown }).message) : null;
            if (msg) setProblem(msg);
          },
        }}
      />
    )}
  </div>;
}
