import { t } from "../i18n";
import { useEffect, useState } from "react";
import { Platform, TxButton, TxDialog, TxField, TxInput, TxSegmented, TxStatus } from "@talyx/sdk";
import { errorText, formatBytes, formatCount, listOf, marketCall, selectionsOf, today, type ExportInput, type Series } from "./data";
import { usePanelContext } from "./context";
import type { ContractTypes } from "../../public/ts/types";
import { isValidDateRange } from "../board/dataPanelShared";

type Format = "parquet" | "csv";
type Adjust = "raw" | "split" | "split_dividend";

/** Sanitize a workspace display name or export title into a safe path segment while preserving Unicode letters/digits. */
export function sanitizeExportSegment(raw: string | null | undefined): string {
  return (raw ?? "")
    .trim()
    .replace(/[<>:"/\\|?*\x00-\x1f]+/g, "-")
    .replace(/\s+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^[-.]+|[-.]+$/g, "")
    .slice(0, 64)
    .replace(/^[-.]+|[-.]+$/g, "");
}

/** Build a clean relative default export folder using the current workspace display name instead of its on-disk folder id. */
export function buildDefaultExportFolder(
  workspaceName: string | null | undefined,
  title: string,
  date: string = today(),
): string {
  const wsPart = sanitizeExportSegment(workspaceName);
  const titlePart = sanitizeExportSegment(title).toLowerCase();
  const parts: string[] = [];
  if (wsPart) parts.push(wsPart);
  if (titlePart && titlePart.toLowerCase() !== wsPart.toLowerCase()) parts.push(titlePart);
  if (parts.length === 0) parts.push("export");
  return `exports/${parts.join("-")}-${date}`;
}


/** Write a dataset, or the chosen series, to files in a folder: Parquet or CSV, with optional date range and adjustment.
    The folder starts inside the workspace's folder; any full path on disk works too. */
export function ExportDialog({ title, series, adjustable, onClose }: { title: string; series: Series[]; adjustable: boolean; onClose: () => void }) {
  const ctx = usePanelContext();
  const [folder, setFolder] = useState("");
  const [format, setFormat] = useState<Format>("parquet");
  const [adjust, setAdjust] = useState<Adjust>("split");
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState<ContractTypes["export"]["output"] | null>(null);
  useEffect(() => {
    let active = true;
    const workspaceId = ctx.workspace.identity.get()?.workspaceId;
    const resolveName = workspaceId
      ? Platform.createClient(ctx)["workspace.list_open"]({})
          .then(records => records.find(item => item.workspaceId === workspaceId)?.name ?? null)
          .catch(() => null)
      : Promise.resolve(null);
    void resolveName.then(workspaceName => {
      if (!active) return;
      const suggestion = buildDefaultExportFolder(workspaceName, title);
      setFolder(current => current || suggestion);
    });
    return () => { active = false; };
  }, [ctx, title]);
  const dateRangeValid = isValidDateRange(startDate, endDate);
  const rows = series.reduce((sum, item) => sum + item.rows, 0);
  // Stored bytes are compressed columns; Parquet comes out about the same, CSV about three times larger.
  const bytes = series.reduce((sum, item) => sum + item.bytes, 0) * (format === "csv" ? 3.1 : 1.05);
  const exportAll = () => {
    if (!dateRangeValid) {
      setProblem(t("Start date must be on or before end date"));
      return;
    }
    setBusy(true); setProblem(null);
    void selectionsOf(ctx, series)
      .then(selections => marketCall(ctx, "export", {
        series: listOf<NonNullable<ExportInput["series"]>>(selections.map(({ instrument, series }) => ({ instrumentId: instrument.instrumentId, series })), 1, 10000),
        format,
        fill: "none",
        allowEmpty: true,
        destination: { folder },
        ...(startDate ? { start: startDate } : {}),
        ...(endDate ? { end: endDate } : {}),
        ...(adjustable ? { adjustment: adjust } : {}),
      }))
      .then(setDone).catch(error => setProblem(errorText(error))).finally(() => setBusy(false));
  };
  return <TxDialog open onOpenChange={value => { if (!value) onClose(); }} title={t("Export {title}", { title })} size="standard" footer={<>
    <span className="tx-secondary tx-num">{done
      ? (() => {
          const writtenRows = formatCount(done.files.reduce((sum, file) => sum + file.rows, 0));
          return done.files.length === 1
            ? t("1 file · {files} rows written", { files: writtenRows })
            : t("{filesCount} files · {files} rows written", { filesCount: done.files.length, files: writtenRows });
        })()
      : t("{seriesCount} series · {rows} rows · ≈ {bytes}", { seriesCount: series.length.toLocaleString("en-US"), rows: formatCount(rows), bytes: formatBytes(bytes) })}</span>
    <span className="tx-spacer" />
    <TxButton size="sm" variant="quiet" onClick={onClose}>{done ? t.c("action", "Close") : t("Cancel")}</TxButton>
    {!done && <TxButton size="sm" variant="primary" loading={busy} disabled={!folder || !dateRangeValid || busy} onClick={exportAll}>{t("Export {seriesCount} series", { seriesCount: series.length.toLocaleString("en-US") })}</TxButton>}
  </>}>
    <div className="market-export">
      <div className="market-import-folder">
        <TxField label={t("Folder")}><TxInput value={folder} onChange={event => setFolder(event.target.value)} placeholder={t("A folder in the workspace, or a full path")} /></TxField>
      </div>
      <TxField label={t("Format")}><TxSegmented value={format} onChange={setFormat} label={t("Format")} options={[{ value: "parquet", label: t("Parquet") }, { value: "csv", label: "CSV" }]} /></TxField>
      <TxField label={t("Date range")}>
        <div className="mkb-dp-period-row">
          <TxInput type="date" className="mkb-num" value={startDate} onChange={e => setStartDate(e.target.value)} aria-label={t("From")} />
          <span>→</span>
          <TxInput type="date" className="mkb-num" value={endDate} onChange={e => setEndDate(e.target.value)} aria-label={t("To")} />
        </div>
      </TxField>
      {!dateRangeValid && <TxStatus tone="failed" label={t("Start date must be on or before end date")} />}
      {adjustable && <TxField label={t("Adjustment")}><TxSegmented value={adjust} onChange={setAdjust} label={t("Adjustment")} options={[
        { value: "raw", label: t("Raw") }, { value: "split", label: t("Splits") }, { value: "split_dividend", label: t("Splits + dividends") },
      ]} /></TxField>}
      {problem && <TxStatus tone="failed" label={problem} />}
      {done?.files.map(file => <div key={file.path ?? ""} className="tx-num tx-secondary market-clip" title={file.path ?? ""}>{file.path}</div>)}
    </div>
  </TxDialog>;
}
