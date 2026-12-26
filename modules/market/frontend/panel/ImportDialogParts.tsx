import { t } from "../i18n";
import {
  TxButton,
  TxField,
  TxInput,
  TxSegmented,
  TxSelect,
  TxStateWord,
  TxTable,
  TxTd,
  TxTh,
  TxTooltip,
} from "@talyx/sdk";
import {
  columnOptionLabel,
  DELIMITER_OPTIONS,
  fileFormatMeta,
  formatEstimatedRows,
  importKindLabel,
  KIND_OPTIONS,
  mappingFieldsForKind,
  MARKET_OPTIONS,
  PRESET_OPTIONS,
  TIMEFRAME_OPTIONS,
  TIMEZONE_OPTIONS,
  type ColumnOverrides,
  type ImportDelimiter,
  type ImportKind,
  type ImportPreset,
  type ImportResult,
  type ScannedFile,
} from "./importUtils";

export type ShowFilter = "all" | "matched" | "unmatched";

export function formatDoneSummary(done: ImportResult | null): string | null {
  if (!done) return null;
  const rows = done.rows.toLocaleString("en-US");
  if (done.instruments === 1) {
    return done.rejectedCount
      ? t("{rows} rows into 1 instrument · {rejectedCount} rows refused", { rows, rejectedCount: done.rejectedCount })
      : t("{rows} rows into 1 instrument", { rows });
  }
  return done.rejectedCount
    ? t("{rows} rows into {instruments} instruments · {rejectedCount} rows refused", {
        rows,
        instruments: done.instruments,
        rejectedCount: done.rejectedCount,
      })
    : t("{rows} rows into {instruments} instruments", { rows, instruments: done.instruments });
}

export function ImportOptionsGrid({
  kind,
  timeframe,
  preset,
  delimiter,
  market,
  timezone,
  onKind,
  onTimeframe,
  onPreset,
  onDelimiter,
  onMarket,
  onTimezone,
}: {
  kind: ImportKind;
  timeframe: string;
  preset: ImportPreset;
  delimiter: ImportDelimiter;
  market: string;
  timezone: string;
  onKind: (value: ImportKind) => void;
  onTimeframe: (value: string) => void;
  onPreset: (value: ImportPreset) => void;
  onDelimiter: (value: ImportDelimiter) => void;
  onMarket: (value: string) => void;
  onTimezone: (value: string) => void;
}) {
  const timeframeDisabled = kind === "quotes" || kind === "trades";
  return (
    <div style={{ marginTop: "var(--tx-space-2)" }}>
      <div className="mkb-dp-import-opts">
        <TxField label={t("Data kind")}>
          <TxSelect value={kind} onChange={e => onKind(e.target.value as ImportKind)} aria-label={t("Data kind")}>
            {KIND_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label()}</option>
            ))}
          </TxSelect>
        </TxField>
        <TxField label={t("Timeframe")}>
          <TxSelect
            value={timeframeDisabled ? "" : timeframe}
            disabled={timeframeDisabled}
            onChange={e => onTimeframe(e.target.value)}
            aria-label={t("Timeframe")}
          >
            {TIMEFRAME_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label()}</option>
            ))}
          </TxSelect>
        </TxField>
        <TxField label={t("Format preset")}>
          <TxSelect value={preset} onChange={e => onPreset(e.target.value as ImportPreset)} aria-label={t("Format preset")}>
            {PRESET_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label()}</option>
            ))}
          </TxSelect>
        </TxField>
      </div>
      <div className="mkb-dp-import-opts">
        <TxField label={t("Delimiter")}>
          <TxSelect value={delimiter} onChange={e => onDelimiter(e.target.value as ImportDelimiter)} aria-label={t("Delimiter")}>
            {DELIMITER_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label()}</option>
            ))}
          </TxSelect>
        </TxField>
        <TxField label={t("Market")}>
          <TxSelect value={market} onChange={e => onMarket(e.target.value)} aria-label={t("Market")}>
            {MARKET_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label()}</option>
            ))}
          </TxSelect>
        </TxField>
        <TxField label={t("Time zone")}>
          <TxSelect value={timezone} onChange={e => onTimezone(e.target.value)} aria-label={t("Time zone")}>
            {TIMEZONE_OPTIONS.map(o => (
              <option key={o.value} value={o.value}>{o.label()}</option>
            ))}
          </TxSelect>
        </TxField>
      </div>
    </div>
  );
}

export function ImportFilesTable({
  files,
  show,
  onShow,
  hasSample,
  showMapper,
  onToggleMapper,
}: {
  files: ScannedFile[];
  show: ShowFilter;
  onShow: (value: ShowFilter) => void;
  hasSample: boolean;
  showMapper: boolean;
  onToggleMapper: () => void;
}) {
  const readable = files.filter(file => !file.problem);
  const uniqueTotal = new Set(files.map(file => file.file)).size;
  const unmatched = readable.filter(file => !file.instrumentId).length;
  const kindsCount = new Set(readable.map(file => `${file.kind ?? "bars"}:${file.timeframe ?? ""}`)).size;
  const shown = files
    .filter(file => show === "all" || (show === "matched") === Boolean(file.instrumentId))
    .sort((a, b) => Number(Boolean(a.instrumentId)) - Number(Boolean(b.instrumentId)));
  const summaryFiles = uniqueTotal === 1 ? t("1 file") : t("{filesCount} files", { filesCount: uniqueTotal });
  const summaryKinds = kindsCount === 1 ? t("1 kind of data") : t("{kinds} kinds of data", { kinds: kindsCount });

  return (
    <>
      <div className="market-import-summary">
        <span className="tx-num">{summaryFiles} · {summaryKinds}</span>
        <span className="tx-spacer" />
        {hasSample && (
          <TxButton size="sm" variant="quiet" onClick={onToggleMapper}>
            {showMapper ? t("Hide column mapping") : t("Column mapping")}
          </TxButton>
        )}
        {files.length > 1 && (
          <TxSegmented
            size="sm"
            value={show}
            onChange={onShow}
            label={t("Show files")}
            options={[
              { value: "all", label: t("All") },
              { value: "matched", label: t("Matched {readableCount}", { readableCount: readable.length - unmatched }) },
              { value: "unmatched", label: t("New {unmatched}", { unmatched }) },
            ]}
          />
        )}
      </div>
      <div className="market-import-files">
        <TxTable stickyHead density="compact">
          <thead>
            <tr>
              <TxTh>{t("File")}</TxTh>
              <TxTh>{t("Data")}</TxTh>
              <TxTh numeric>{t("Rows")}</TxTh>
              <TxTh>{t("Instrument")}</TxTh>
            </tr>
          </thead>
          <tbody>
            {shown.map((file, idx) => {
              const meta = fileFormatMeta(file);
              const rowText = formatEstimatedRows(file.rows, file.estimated);
              return (
                <tr key={`${file.file}:${file.code ?? ""}:${idx}`}>
                  <TxTd className="tx-num">
                    <div>{file.file}</div>
                    {meta && <div className="tx-muted">{meta}</div>}
                  </TxTd>
                  <TxTd>{file.problem ? "" : importKindLabel(file.kind, file.timeframe)}</TxTd>
                  <TxTd numeric>
                    {file.estimated ? (
                      <TxTooltip label={t("Estimated from file sample")}><span>{rowText}</span></TxTooltip>
                    ) : rowText}
                    {file.rejected ? <span className="tx-muted">{t(" · {rejected} refused", { rejected: file.rejected })}</span> : null}
                  </TxTd>
                  <TxTd>
                    {file.problem ? (
                      <TxStateWord tone="watch">{file.problem}</TxStateWord>
                    ) : file.instrumentId ? (
                      `${file.market} · ${file.code}`
                    ) : (
                      <TxTooltip label={t("No existing Market instrument; will import as custom {market} · {code}", { market: String(file.market ?? ""), code: String(file.code) })}>
                        <span className="tx-secondary">{t("New · {code}", { code: String(file.code) })}</span>
                      </TxTooltip>
                    )}
                  </TxTd>
                </tr>
              );
            })}
          </tbody>
        </TxTable>
      </div>
    </>
  );
}

export function ImportColumnMapper({
  file,
  activeKind,
  overrides,
  busy,
  onOverride,
  onReset,
  onApply,
}: {
  file: ScannedFile;
  activeKind: string;
  overrides: ColumnOverrides;
  busy: boolean;
  onOverride: (field: string, value: string) => void;
  onReset: () => void;
  onApply: () => void;
}) {
  const columns = file.columns ?? [];
  const sampleRows = file.sampleRows ?? [];
  const fields = mappingFieldsForKind(activeKind);

  return (
    <div
      style={{
        marginTop: "var(--tx-space-3)",
        paddingTop: "var(--tx-space-3)",
        borderTop: "var(--tx-hairline) solid var(--tx-line)",
        display: "flex",
        flexDirection: "column",
        gap: "var(--tx-space-2)",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: "var(--tx-space-2)" }}>
        <span className="tx-secondary">{t("Sample rows ({file})", { file: file.file })}</span>
        <span className="tx-spacer" />
        {Object.keys(overrides).length > 0 && (
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={onReset}>{t("Reset mapping")}</TxButton>
        )}
        <TxButton size="sm" disabled={busy} onClick={onApply}>{t("Apply mapping")}</TxButton>
      </div>
      <div style={{ overflowX: "auto" }}>
        <TxTable density="compact">
          <thead>
            <tr>
              {columns.map((col, idx) => (
                <TxTh key={`${col}:${idx}`} className="tx-num">{columnOptionLabel(col, idx, file.hasHeader)}</TxTh>
              ))}
            </tr>
          </thead>
          <tbody>
            {sampleRows.map((row, rIdx) => (
              <tr key={rIdx}>
                {columns.map((_, cIdx) => (
                  <TxTd key={cIdx} className="tx-num">{row[cIdx] ?? ""}</TxTd>
                ))}
              </tr>
            ))}
          </tbody>
        </TxTable>
      </div>
      <div className="mkb-dp-import-opts">
        {fields.map(field => {
          const detected = file.detectedMapping?.[field.key] ?? "";
          return (
            <TxField key={field.key} label={field.label()}>
              <TxSelect
                value={overrides[field.key] ?? ""}
                aria-label={field.label()}
                onChange={e => onOverride(field.key, e.target.value)}
              >
                <option value="">{detected ? t("Auto ({col})", { col: detected }) : t("Auto")}</option>
                {columns.map((col, idx) => (
                  <option key={`${col}:${idx}`} value={String(idx)}>
                    {columnOptionLabel(col, idx, file.hasHeader)}
                  </option>
                ))}
              </TxSelect>
            </TxField>
          );
        })}
      </div>
    </div>
  );
}

export function ImportPathBar({
  targetPath,
  busy,
  scanning,
  pickerHint,
  showOptions,
  hasCustomOptions,
  onToggleOptions,
  onPathChange,
  onBrowse,
  onRead,
}: {
  targetPath: string;
  busy: boolean;
  scanning: boolean;
  pickerHint: string | null;
  showOptions: boolean;
  hasCustomOptions: boolean;
  onToggleOptions: () => void;
  onPathChange: (value: string) => void;
  onBrowse: (mode: "file" | "folder") => void;
  onRead: () => void;
}) {
  return (
    <>
      <div className="market-import-folder">
        <TxField label={t("File or folder")}>
          <TxInput
            value={targetPath}
            onChange={event => onPathChange(event.target.value)}
            placeholder={t("A file or folder path in the workspace, or a full path")}
          />
        </TxField>
        <TxButton variant="quiet" disabled={busy} onClick={() => onBrowse("file")}>{t("Browse file…")}</TxButton>
        <TxButton variant="quiet" disabled={busy} onClick={() => onBrowse("folder")}>{t("Browse folder…")}</TxButton>
        <TxButton loading={scanning} onClick={onRead}>{t("Read")}</TxButton>
      </div>
      <div className="mkb-dp-import-bar">
        <TxButton size="sm" variant="quiet" onClick={onToggleOptions}>
          {showOptions
            ? t("Hide format options")
            : hasCustomOptions
              ? t("Format options (custom)")
              : t("Format options")}
        </TxButton>
        {pickerHint && <span className="tx-secondary">{pickerHint}</span>}
      </div>
    </>
  );
}

export function ImportDoneView({ done, summary }: { done: ImportResult; summary: string | null }) {
  const customCount = done.unmatchedCount ?? 0;
  const customCodes = (done.unmatched ?? []).slice(0, 8).join(", ");
  return (
    <div className="mkb-dp-import-done">
      {summary && (
        <div className="mkb-dp-import-done-title">
          <TxStateWord tone="ok">{summary}</TxStateWord>
        </div>
      )}
      {customCount > 0 && customCodes && (
        <div className="tx-secondary">
          {t("Created {count} custom instrument(s): {codes}", {
            count: customCount,
            codes: customCodes,
          })}
        </div>
      )}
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
  );
}
