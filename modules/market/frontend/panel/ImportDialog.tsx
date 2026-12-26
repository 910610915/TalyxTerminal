import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxDialog, TxStatus } from "@talyx/sdk";
import { errorText, panelCall } from "./data";
import { usePanelContext } from "./context";
import {
  buildImportSpec,
  isUnsupportedPickerError,
  needsMappingReview,
  pickInspectableFile,
  type ColumnOverrides,
  type ImportDelimiter,
  type ImportKind,
  type ImportPreset,
  type ImportResult,
  type ScannedFile,
} from "./importUtils";
import {
  formatDoneSummary,
  ImportColumnMapper,
  ImportDoneView,
  ImportFilesTable,
  ImportOptionsGrid,
  ImportPathBar,
  type ShowFilter,
} from "./ImportDialogParts";

const DATA_FILE_FILTERS = [
  { name: "CSV / TSV / TXT / Parquet", extensions: ["csv", "tsv", "txt", "parquet"] },
];

/** Import a single file or folder: relative paths resolve inside the workspace folder, absolute paths anywhere on disk.
    Preview reads only a small head sample so large files return in milliseconds; nothing is written until Import. */
export function ImportDialog({ onClose, onImported }: { onClose: () => void; onImported: () => void }) {
  const ctx = usePanelContext();
  const [targetPath, setTargetPath] = useState("");
  const [kind, setKind] = useState<ImportKind>("");
  const [timeframe, setTimeframe] = useState("");
  const [preset, setPreset] = useState<ImportPreset>("");
  const [delimiter, setDelimiter] = useState<ImportDelimiter>("");
  const [market, setMarket] = useState("");
  const [timezone, setTimezone] = useState("");
  const [columnOverrides, setColumnOverrides] = useState<ColumnOverrides>({});
  const [showOptions, setShowOptions] = useState(false);
  const [showMapper, setShowMapper] = useState(false);
  const [pickerHint, setPickerHint] = useState<string | null>(null);
  const [files, setFiles] = useState<ScannedFile[] | null>(null);
  const [show, setShow] = useState<ShowFilter>("all");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState<ImportResult | null>(null);

  const buildSpec = (cols: ColumnOverrides = columnOverrides) =>
    buildImportSpec({ kind, timeframe, preset, delimiter, market, timezone, columns: cols });
  const resetPreview = () => { setFiles(null); setDone(null); };
  const resetAll = () => {
    setTargetPath(""); setKind(""); setTimeframe(""); setPreset(""); setDelimiter(""); setMarket(""); setTimezone("");
    setColumnOverrides({}); setShowOptions(false); setShowMapper(false); setPickerHint(null);
    setFiles(null); setShow("all"); setProblem(null); setDone(null);
  };

  const runScan = (pathOverride?: string, colsOverride?: ColumnOverrides) => {
    setBusy(true); setProblem(null); setDone(null);
    void panelCall<{ files: ScannedFile[]; folder: string }>(ctx, "scan", {
      folder: (pathOverride ?? targetPath).trim() || null,
      spec: buildSpec(colsOverride ?? columnOverrides),
    })
      .then(v => {
        setFiles(v.files); setTargetPath(v.folder);
        if (v.files.some(file => Boolean(file.problem))) setShowOptions(true);
        if (needsMappingReview(v.files)) setShowMapper(true);
      })
      .catch(err => { setFiles(null); setProblem(errorText(err)); })
      .finally(() => setBusy(false));
  };

  const browse = (mode: "file" | "folder") => {
    const pickPath = ctx.platform?.files?.pickPath;
    if (!pickPath) { setPickerHint(t("File picker is unavailable in browser mode; enter a path directly.")); return; }
    setPickerHint(null);
    void pickPath({
      mode,
      title: mode === "file" ? t("Choose data file") : t("Choose data folder"),
      ...(mode === "file" ? { filters: DATA_FILE_FILTERS } : {}),
    })
      .then(picked => {
        if (!picked) return;
        setTargetPath(picked); resetPreview(); setColumnOverrides({}); setShowMapper(false);
        runScan(picked, {});
      })
      .catch(err => {
        if (isUnsupportedPickerError(err)) setPickerHint(t("File picker is unavailable in browser mode; enter a path directly."));
        else setProblem(errorText(err));
      });
  };

  const importAll = () => {
    setBusy(true); setProblem(null);
    void panelCall<ImportResult>(ctx, "import", { folder: targetPath, spec: buildSpec() })
      .then(v => { setDone(v); onImported(); })
      .catch(err => setProblem(errorText(err)))
      .finally(() => setBusy(false));
  };

  const readable = (files ?? []).filter(file => !file.problem);
  const uniqueReadable = new Set(readable.map(file => file.file)).size;
  const inspectFile = pickInspectableFile(files);
  const doneSummary = formatDoneSummary(done);
  const hasCustomOptions = Boolean(kind || timeframe || preset || delimiter || market || timezone);
  const importLabel = uniqueReadable === 1
    ? t("Import 1 file")
    : uniqueReadable > 1 ? t("Import {readableCount} files", { readableCount: uniqueReadable }) : t("Import");

  return (
    <TxDialog
      open
      onOpenChange={value => { if (!value) onClose(); }}
      title={t("Import data")}
      size="wide"
      className="market-import"
      footer={<>
        <span className="tx-spacer" />
        {done && <TxButton size="sm" variant="quiet" onClick={resetAll}>{t("Import more")}</TxButton>}
        <TxButton size="sm" variant={done ? "primary" : "quiet"} onClick={onClose}>{done ? t.c("action", "Close") : t("Cancel")}</TxButton>
        {!done && <TxButton size="sm" variant="primary" loading={busy && files !== null} disabled={!readable.length || busy} onClick={importAll}>{importLabel}</TxButton>}
      </>}
    >
      {!done && (
        <ImportPathBar
          targetPath={targetPath} busy={busy} scanning={busy && files === null} pickerHint={pickerHint}
          showOptions={showOptions} hasCustomOptions={hasCustomOptions}
          onToggleOptions={() => setShowOptions(prev => !prev)}
          onPathChange={val => { setTargetPath(val); resetPreview(); setColumnOverrides({}); setShowMapper(false); }}
          onBrowse={browse} onRead={() => runScan()}
        />
      )}
      {!done && showOptions && (
        <ImportOptionsGrid
          kind={kind} timeframe={timeframe} preset={preset} delimiter={delimiter} market={market} timezone={timezone}
          onKind={v => { setKind(v); resetPreview(); }} onTimeframe={v => { setTimeframe(v); resetPreview(); }}
          onPreset={v => { setPreset(v); resetPreview(); }} onDelimiter={v => { setDelimiter(v); resetPreview(); }}
          onMarket={v => { setMarket(v); resetPreview(); }} onTimezone={v => { setTimezone(v); resetPreview(); }}
        />
      )}
      {problem && <TxStatus tone="failed" label={problem} />}
      {done && <ImportDoneView done={done} summary={doneSummary} />}
      {files && !done && <>
        <ImportFilesTable
          files={files} show={show} onShow={setShow}
          hasSample={Boolean(inspectFile && (inspectFile.sampleRows?.length ?? 0) > 0)}
          showMapper={showMapper} onToggleMapper={() => setShowMapper(prev => !prev)}
        />
        {showMapper && inspectFile && (inspectFile.sampleRows?.length ?? 0) > 0 && (
          <ImportColumnMapper
            file={inspectFile} activeKind={kind || inspectFile.kind || "bars"} overrides={columnOverrides} busy={busy}
            onOverride={(field, val) => setColumnOverrides(prev => { const next = { ...prev }; if (val) next[field] = val; else delete next[field]; return next; })}
            onReset={() => { setColumnOverrides({}); runScan(undefined, {}); }}
            onApply={() => runScan()}
          />
        )}
      </>}
    </TxDialog>
  );
}
