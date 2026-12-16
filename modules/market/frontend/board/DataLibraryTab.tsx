/* Market Data panel · Library tab: local dataset overview, coverage bars, active jobs, and detail drawer. */
import { MarketPanel } from "../panel/MarketPanel";
import { marketPanelStyles } from "../panel/styles";
import { useContext, useEffect, useMemo, useState, type MutableRefObject } from "react";
import {
  ModuleContextProvider, TxButton, TxEmpty, TxIcon, TxIconButton, TxProgress,
} from "@talyx/sdk";
import { t } from "../i18n";
import { errorText, formatBytes, panelCall, tasksOf, type DatasetRow, type JobRow, type Library } from "../panel/data";
import {
  buildChartObjectId, datasetKindLabel, marketLabel, type LiveSourceRow, type RecordingRow,
} from "./dataPanelShared";
import { compact, num } from "./format";
import { QuoteTable, type Column, type Group } from "./QuoteTable";

const Y0 = 1990;
const Y1 = 2027;
const yearPct = (iso: string) => {
  const y = Number(iso.slice(0, 4)) + (Number(iso.slice(5, 7) || 1) - 1) / 12;
  return Math.max(0, Math.min(100, ((y - Y0) / (Y1 - Y0)) * 100));
};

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

export function DataLibraryTab({
  library, loaded, loadError, jobs, recordings, sources, autoUpdate, narrow,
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
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    if (narrow) setDrawerOpen(false);
  }, [narrow]);

  useEffect(() => {
    onEscapeRef.current = () => {
      if (manage) { setManage(false); return true; }
      if (narrow && drawerOpen) {
        setDrawerOpen(false);
        return true;
      }
      return false;
    };
    return () => { onEscapeRef.current = null; };
  }, [manage, narrow, drawerOpen, onEscapeRef]);

  const sourceNames = useMemo(
    () => Object.fromEntries(sources.map(s => [s.source.sourceId, t(s.source.name)])),
    [sources],
  );

  const entries = useMemo<LibEntry[]>(() => {
    const list: LibEntry[] = [];
    for (const ds of library?.datasets ?? []) {
      const dsAny = ds as DatasetRow & { priceBasis?: string; sampleInstrumentId?: string };
      list.push({
        id: ds.id,
        venue: ds.dataset,
        kindLabel: datasetKindLabel(ds.kind, ds.timeframe, dsAny.priceBasis, {
          provider: ds.provider,
          key: ds.key,
          metricLabel: ds.metricLabel,
        }),
        instruments: ds.instruments,
        rows: ds.rows,
        bytes: ds.bytes,
        first: (ds.first || "").slice(0, 10),
        last: (ds.last || "").slice(0, 10),
        gaps: ds.fillableGaps,
        source: ds.sources.map(id => sourceNames[id] ?? marketLabel(id)).join(", ") || "—",
        priceBasis: dsAny.priceBasis || "last",
        sampleInstrumentId: dsAny.sampleInstrumentId,
        dataset: ds,
      });
    }
    for (const rec of recordings) {
      list.push({
        id: `rec:${rec.id}`,
        venue: rec.venue,
        kindLabel: `${datasetKindLabel(rec.kind, null)} · ${rec.symbol}`,
        instruments: 1,
        rows: rec.rows,
        bytes: 0,
        first: (rec.createdAt || "").slice(0, 10),
        last: rec.active ? t("Recording") : (rec.lastAt || "").slice(0, 10) || "—",
        gaps: 0,
        source: t("Live"),
        priceBasis: "last",
        sampleInstrumentId: rec.instrumentId,
        recording: rec,
      });
    }
    return list;
  }, [library, recordings, sourceNames]);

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
  const showSide = !narrow || drawerOpen;
  const activeTasks = useMemo(() => tasksOf(jobs).filter(task => task.state !== "done" && task.state !== "cancelled"), [jobs]);

  const openInChart = (entry: LibEntry) => {
    if (!entry.sampleInstrumentId) return;
    const hasAltBasis = entry.dataset != null && entries.some(
      other => other.dataset != null
        && other.venue === entry.venue
        && other.dataset.kind === entry.dataset!.kind
        && other.dataset.timeframe === entry.dataset!.timeframe
        && other.priceBasis !== "last",
    );
    const basisArg = entry.priceBasis !== "last" || hasAltBasis ? entry.priceBasis : undefined;
    void ctx.platform.panels.openTarget({
      module: "chart",
      panelType: "main",
      objectId: buildChartObjectId(entry.sampleInstrumentId, basisArg),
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

  const controlJob = async (op: "cancel" | "resume", jobId: string) => {
    setProblem(null);
    try {
      await panelCall(ctx, op, { jobId });
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    }
  };

  const columns: Column<LibEntry>[] = [
    { key: "kind", label: t("Kind"), w: 0, cell: r => r.kindLabel, cls: "k" },
    { key: "instruments", label: t("Instruments"), w: 84, numeric: true, cell: r => num(r.instruments, 0), cls: "q" },
    ...(narrow ? [] : [{
      key: "cv",
      label: <div className="mkb-dp-axis">{[1990, 2000, 2010, 2020].map(y => <span key={y} style={{ left: `${((y - Y0) / (Y1 - Y0)) * 100}%` }}>{y}</span>)}</div>,
      w: 220,
      thCls: "cv",
      cell: (r: LibEntry) => {
        if (!r.first || !r.last || r.recording) return <div className="mkb-dp-cov"><i style={{ left: "96%", width: "4%" }} /></div>;
        const a = yearPct(r.first), b = Math.max(a + 1, yearPct(r.last));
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
    <div className="mkb-dp-main">
      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
      <div><TxButton size="sm" onClick={() => setManage(true)}>{t("Manage instruments")}</TxButton></div>
      {renderBody()}
    </div>
    {narrow && showSide && <div className="mkb-dp-backdrop" onClick={() => setDrawerOpen(false)} />}
    {showSide && <aside className="mkb-dp-side" data-drawer={narrow ? "true" : undefined} data-empty={!chosen && activeTasks.length === 0 ? "" : undefined}>
      {activeTasks.length > 0 && <div className="mkb-dp-jobs">
        <h3>{t("Getting now")}</h3>
        {activeTasks.map(task => (
          <div key={task.id} className="mkb-dp-job">
            <div className="l1">
              <span className="what">{task.title}</span>
              {(task.state === "interrupted" || task.state === "waiting") && (
                <TxButton size="sm" variant="quiet" onClick={() => void controlJob("resume", task.id)}><span>{t("Resume")}</span></TxButton>
              )}
              <TxButton size="sm" variant="quiet" onClick={() => void controlJob("cancel", task.id)}><span>{t("Cancel")}</span></TxButton>
            </div>
            <TxProgress value={(task.done / Math.max(1, task.total)) * 100} />
            <div className="l3">
              <span className="mkb-num">{task.done} / {task.total}</span>
              <span className="jst">{task.text || task.detail}</span>
            </div>
          </div>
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
          <h2>{marketLabel(chosen.venue)} · {chosen.kindLabel}</h2>
          <span className="where" />
          {chosen.recording?.active && <TxButton size="sm" variant="quiet" onClick={() => void stopRecording(chosen.recording!.id)}>
            <span>{t("Stop recording")}</span>
          </TxButton>}
          {chosen.sampleInstrumentId && <TxButton size="sm" variant="quiet" onClick={() => openInChart(chosen)}>
            <TxIcon name="line-chart" /><span>{t("Open in Chart")}</span>
          </TxButton>}
          {narrow && <TxIconButton size="sm" icon="arrow-left" label={t("Back")} onClick={() => setDrawerOpen(false)} />}
        </div>
        <div className="mkb-f-body">
          <div className="mkb-f-stats mkb-dp-stats">
            <div><span>{t("Instruments")}</span><span className="mkb-num">{num(chosen.instruments, 0)}</span></div>
            <div><span>{t("rows")}</span><span className="mkb-num">{compact(chosen.rows)}</span></div>
            <div><span>{t("Size")}</span><span className="mkb-num">{chosen.bytes ? formatBytes(chosen.bytes) : "—"}</span></div>
            <div><span>{t("From")}</span><span className="mkb-num">{chosen.first || "—"}</span></div>
            <div><span>{t("To")}</span><span className="mkb-num">{chosen.last || "—"}</span></div>
            <div><span>{t("Source")}</span><span>{chosen.source}</span></div>
          </div>
          {chosen.recording?.error && <div className="mkb-dp-fail"><span className="mkb-fixing">{t("Failed")}</span><p>{chosen.recording.error}</p></div>}
          {chosen.dataset && <div className="mkb-f-sec">
            <div className="mkb-dp-acts">
              <TxButton size="sm" onClick={() => onExport(chosen.dataset!)}><span>{t("Export")}</span></TxButton>
            </div>
          </div>}
        </div>
      </> : <div className="mkb-f-body"><TxEmpty title={t("Select a dataset")} /></div>}
    </aside>}
  </div>;
}
