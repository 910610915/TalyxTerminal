import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxDialog, TxField, TxInput, TxSegmented, TxSelect, TxStateWord, TxStatus, TxTable, TxTd, TxTh, TxTooltip } from "@talyx/sdk";
import { errorText, kindLabel, panelCall } from "./data";
import { usePanelContext } from "./context";

type Show = "all" | "matched" | "unmatched";

interface ScannedFile { file: string; kind?: string; timeframe?: string | null; market?: string; code?: string; rows?: number; rejected?: number; instrumentId?: string | null; problem?: string }
interface ImportResult { rows: number; instruments: number; matched?: number; unmatchedCount?: number; rejectedCount: number; rejectedRows: { line: number; reason: string }[] }

const MARKET_OPTIONS = [
  { value: "", label: () => t("Auto-detect") },
  { value: "US", label: () => t("US") },
  { value: "CN", label: () => t("A-shares") },
  { value: "HK", label: () => t("HK") },
  { value: "TW", label: () => t("Taiwan") },
  { value: "FX", label: () => t("FX and metals") },
  { value: "binance", label: () => "Binance" },
  { value: "okx", label: () => "OKX" },
  { value: "bybit", label: () => "Bybit" },
];

const TIMEFRAME_OPTIONS = [
  { value: "", label: () => t("Auto-detect") },
  { value: "1m", label: () => t("1 minute") },
  { value: "5m", label: () => t("5 minutes") },
  { value: "15m", label: () => t("15 minutes") },
  { value: "30m", label: () => t("30 minutes") },
  { value: "1h", label: () => t("1 hour") },
  { value: "4h", label: () => t("4 hours") },
  { value: "1d", label: () => t("Daily") },
];

const TIMEZONE_OPTIONS = [
  { value: "", label: () => t("Auto-detect") },
  { value: "UTC", label: () => "UTC" },
  { value: "America/New_York", label: () => "America/New_York" },
  { value: "Asia/Shanghai", label: () => "Asia/Shanghai" },
  { value: "Asia/Hong_Kong", label: () => "Asia/Hong_Kong" },
  { value: "Asia/Taipei", label: () => "Asia/Taipei" },
  { value: "Europe/London", label: () => "Europe/London" },
];

/** Import a folder: a relative folder is inside the workspace's folder, an absolute one anywhere on disk. Files are read
    first and shown with what each becomes; nothing is written until Import. Stays open after import to display summary & rejected rows. */
export function ImportDialog({ onClose, onImported }: { onClose: () => void; onImported: () => void }) {
  const ctx = usePanelContext();
  const [folder, setFolder] = useState("");
  const [market, setMarket] = useState("");
  const [timeframe, setTimeframe] = useState("");
  const [timezone, setTimezone] = useState("");
  const [files, setFiles] = useState<ScannedFile[] | null>(null);
  const [show, setShow] = useState<Show>("all");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState<ImportResult | null>(null);

  const buildSpec = () => {
    const spec: Record<string, string> = {};
    if (market) spec.market = market;
    if (timeframe) spec.timeframe = timeframe;
    if (timezone) spec.timezone = timezone;
    return spec;
  };

  const read = () => {
    setBusy(true); setProblem(null); setDone(null);
    void panelCall<{ files: ScannedFile[]; folder: string }>(ctx, "scan", { folder: folder.trim() || null, spec: buildSpec() })
      .then(value => { setFiles(value.files); setFolder(value.folder); })
      .catch(error => { setFiles(null); setProblem(errorText(error)); }).finally(() => setBusy(false));
  };
  const importAll = () => {
    setBusy(true); setProblem(null);
    void panelCall<ImportResult>(ctx, "import", { folder, spec: buildSpec() })
      .then(value => { setDone(value); onImported(); })
      .catch(error => setProblem(errorText(error))).finally(() => setBusy(false));
  };
  const readable = (files ?? []).filter(file => !file.problem);
  const uniqueTotal = new Set((files ?? []).map(file => file.file)).size;
  const uniqueReadable = new Set(readable.map(file => file.file)).size;
  const unmatched = readable.filter(file => !file.instrumentId).length;
  const kinds = new Set(readable.map(file => file.timeframe)).size;
  const shown = (files ?? []).filter(file => show === "all" || (show === "matched") === Boolean(file.instrumentId))
    .sort((a, b) => Number(Boolean(a.instrumentId)) - Number(Boolean(b.instrumentId)));
  const doneSummary = done ? (
    done.instruments === 1
      ? (done.rejectedCount
        ? t("{rows} rows into 1 instrument · {rejectedCount} rows refused", { rows: done.rows.toLocaleString("en-US"), rejectedCount: done.rejectedCount })
        : t("{rows} rows into 1 instrument", { rows: done.rows.toLocaleString("en-US") }))
      : (done.rejectedCount
        ? t("{rows} rows into {instruments} instruments · {rejectedCount} rows refused", { rows: done.rows.toLocaleString("en-US"), instruments: done.instruments, rejectedCount: done.rejectedCount })
        : t("{rows} rows into {instruments} instruments", { rows: done.rows.toLocaleString("en-US"), instruments: done.instruments }))
  ) : null;
  const importLabel = uniqueReadable === 1
    ? t("Import 1 file")
    : uniqueReadable > 1
      ? t("Import {readableCount} files", { readableCount: uniqueReadable })
      : t("Import");
  const summaryFiles = uniqueTotal === 1 ? t("1 file") : t("{filesCount} files", { filesCount: uniqueTotal });
  const summaryKinds = kinds === 1 ? t("1 kind of data") : t("{kinds} kinds of data", { kinds });
  return <TxDialog open onOpenChange={value => { if (!value) onClose(); }} title={t("Import data")} size="wide" className="market-import" footer={<>
    {doneSummary && <span className="tx-secondary tx-num">{doneSummary}</span>}
    <span className="tx-spacer" />
    <TxButton size="sm" variant="quiet" onClick={onClose}>{done ? t.c("action", "Close") : t("Cancel")}</TxButton>
    {!done && <TxButton size="sm" variant="primary" loading={busy && files !== null} disabled={!readable.length || busy} onClick={importAll}>{importLabel}</TxButton>}
  </>}>
    <div className="market-import-folder">
      <TxField label={t("Folder")}><TxInput value={folder} onChange={event => { setFolder(event.target.value); setFiles(null); setDone(null); }} placeholder={t("A folder in the workspace, or a full path")} /></TxField>
      <TxButton loading={busy && files === null} onClick={read}>{t("Read")}</TxButton>
    </div>
    {!done && (
      <div className="mkb-dp-import-opts">
        <TxField label={t("Market")}>
          <TxSelect value={market} onChange={e => { setMarket(e.target.value); setFiles(null); }} aria-label={t("Market")}>
            {MARKET_OPTIONS.map(o => <option key={o.value} value={o.value}>{o.label()}</option>)}
          </TxSelect>
        </TxField>
        <TxField label={t("Timeframe")}>
          <TxSelect value={timeframe} onChange={e => { setTimeframe(e.target.value); setFiles(null); }} aria-label={t("Timeframe")}>
            {TIMEFRAME_OPTIONS.map(o => <option key={o.value} value={o.value}>{o.label()}</option>)}
          </TxSelect>
        </TxField>
        <TxField label={t("Time zone")}>
          <TxSelect value={timezone} onChange={e => { setTimezone(e.target.value); setFiles(null); }} aria-label={t("Time zone")}>
            {TIMEZONE_OPTIONS.map(o => <option key={o.value} value={o.value}>{o.label()}</option>)}
          </TxSelect>
        </TxField>
      </div>
    )}
    {problem && <TxStatus tone="failed" label={problem} />}
    {done && (
      <div className="mkb-dp-import-done">
        {doneSummary && <div className="mkb-dp-import-done-title">{doneSummary}</div>}
        {done.rejectedRows.length > 0 && (
          <div className="market-import-files">
            {done.rejectedRows.map((row, idx) => (
              <div key={`${row.reason}:${row.line}:${idx}`} className="tx-secondary">
                {t("Line {line}: {reason}", { line: row.line, reason: row.reason })}
              </div>
            ))}
          </div>
        )}
      </div>
    )}
    {files && !done && <>
      <div className="market-import-summary">
        <span className="tx-num">{summaryFiles} · {summaryKinds}</span>
        <span className="tx-spacer" />
        <TxSegmented size="sm" value={show} onChange={setShow} label={t("Show files")} options={[
          { value: "all", label: t("All") },
          { value: "matched", label: t("Matched {readableCount}", { readableCount: readable.length - unmatched }) },
          { value: "unmatched", label: t("Not matched {unmatched}", { unmatched }) },
        ]} />
      </div>
      <div className="market-import-files">
        <TxTable stickyHead density="compact">
          <thead><tr><TxTh>{t("File")}</TxTh><TxTh>{t("Data")}</TxTh><TxTh numeric>{t("Rows")}</TxTh><TxTh>{t("Instrument")}</TxTh></tr></thead>
          <tbody>{shown.map(file => <tr key={`${file.file}:${file.code ?? ""}`}>
            <TxTd className="tx-num">{file.file}</TxTd><TxTd>{file.problem ? "" : kindLabel("ohlcv", file.timeframe ?? null)}</TxTd>
            <TxTd numeric>{file.rows?.toLocaleString("en-US") ?? ""}{file.rejected ? <span className="tx-muted">{t(" · {rejected} refused", { rejected: file.rejected })}</span> : null}</TxTd>
            <TxTd>{file.problem ? <TxStateWord tone="watch">{file.problem}</TxStateWord> : file.instrumentId ? `${file.market} · ${file.code}`
              : <TxTooltip label={t("No Market instrument. Imported as {code}", { code: String(file.code) })}><span><TxStateWord tone="watch">{t("Not matched")}</TxStateWord></span></TxTooltip>}</TxTd>
          </tr>)}</tbody>
        </TxTable>
      </div>
    </>}
  </TxDialog>;
}
