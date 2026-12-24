/* 3-Step Local CSV / Parquet Preview Import Wizard (liquid-glass TxDialog + solid preview tables).
   Step 1: Snapshot kind, workspace vs desktop file path & column mappings.
   Step 2: Timing semantics (availableAt / closeAt / openAt, non-trading day alignment, currency/calendar/netOfCost).
   Step 3: Point-in-time symbol resolution preview (matched / ambiguous / unmatched), conflict handling & publish. */
import { t } from "../i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ContractError,
  TxButton,
  TxCheckbox,
  TxDialog,
  TxField,
  TxIcon,
  TxInput,
  TxSegmented,
  TxSelect,
  TxTable,
  TxTd,
  TxTh,
} from "@talyx/sdk";
import { nf } from "./format";
import type {
  ImportKind,
  ImportPreviewRequest,
  ImportPreviewView,
  LibraryApi,
} from "./api";
import type { PublishSnapshotResult } from "../../public/ts/types";

export type WizardStep = 1 | 2 | 3;

export interface ImportWizardState {
  kind: ImportKind;
  outsideWorkspace: boolean;
  filePath: string;
  dateCol: string;
  symbolCol: string;
  valueCol: string;
  fieldCol: string;
  availableAtCol: string;
  validUntilCol: string;
  timingRule: "closeAt" | "openAt";
  nonTradingDay: "previous_close" | "error";
  marketHint: string;
  timezone: string;
  currency: string;
  calendarId: string;
  netOfCost: boolean;
  name: string;
  note: string;
}

export interface InitialImportTarget {
  itemId: string;
  name: string;
  kind: ImportKind;
}

export function defaultSnapshotName(filePath: string): string {
  const clean = filePath.trim().replaceAll("\\", "/");
  const base = clean.split("/").pop() ?? "";
  return base.replace(/\.(csv|parquet)$/i, "").trim();
}

export function initialWizardState(target?: InitialImportTarget): ImportWizardState {
  const kind: ImportKind = target?.kind ?? "signal";
  return {
    kind,
    outsideWorkspace: false,
    filePath: "",
    dateCol: "date",
    symbolCol: "symbol",
    valueCol: kind === "strategy_returns" ? "return" : "value",
    fieldCol: "",
    availableAtCol: "",
    validUntilCol: "",
    timingRule: "closeAt",
    nonTradingDay: "previous_close",
    marketHint: "",
    timezone: "",
    currency: "USD",
    calendarId: "XNYS",
    netOfCost: true,
    name: target?.name ?? "",
    note: "",
  };
}

export function canAdvanceStep1(state: ImportWizardState): boolean {
  if (!state.filePath.trim()) return false;
  if (!state.dateCol.trim() || !state.valueCol.trim()) return false;
  if (state.kind === "signal" && !state.symbolCol.trim()) return false;
  return true;
}

export function canAdvanceStep2(state: ImportWizardState): boolean {
  if (state.kind === "strategy_returns") {
    if (!state.currency.trim() || !state.calendarId.trim()) return false;
  }
  return true;
}

export function buildPreviewRequest(state: ImportWizardState): ImportPreviewRequest {
  return {
    filePath: state.filePath.trim(),
    kind: state.kind,
    outsideWorkspace: state.outsideWorkspace,
    columns: {
      date: state.dateCol.trim(),
      value: state.valueCol.trim(),
      ...(state.kind === "signal" ? { symbol: state.symbolCol.trim() } : {}),
      ...(state.fieldCol.trim() ? { field: state.fieldCol.trim() } : {}),
      ...(state.kind === "signal" && state.validUntilCol.trim() ? { validUntil: state.validUntilCol.trim() } : {}),
      ...(state.availableAtCol.trim() ? { availableAt: state.availableAtCol.trim() } : {}),
    },
    ...(state.marketHint.trim() ? { marketHint: state.marketHint.trim() } : {}),
    ...(!state.availableAtCol.trim() ? { timingRule: state.timingRule } : {}),
    nonTradingDay: state.nonTradingDay,
    ...(state.timezone.trim() ? { timezone: state.timezone.trim() } : {}),
    ...(state.kind === "strategy_returns"
      ? {
          currency: state.currency.trim(),
          calendarId: state.calendarId.trim(),
          netOfCost: state.netOfCost,
        }
      : {}),
  };
}

export function unresolvedImportIssues(
  preview: ImportPreviewView | null,
  resolutions: Record<string, string>,
  skipUnmatched: boolean,
): { ambiguousLeft: number; unmatchedLeft: number; ready: boolean } {
  if (!preview) return { ambiguousLeft: 0, unmatchedLeft: 0, ready: false };
  const ambiguousLeft = preview.ambiguous.filter(entry => !resolutions[entry.rowKey ?? entry.input]).length;
  const unmatchedLeft = preview.unmatched.filter(entry => !resolutions[entry.rowKey ?? entry.input]).length;
  const ready = ambiguousLeft === 0 && (unmatchedLeft === 0 || skipUnmatched);
  return { ambiguousLeft, unmatchedLeft, ready };
}

export function ImportWizard({
  api,
  open,
  initialTarget,
  onClose,
  onPublished,
}: {
  api: LibraryApi;
  open: boolean;
  initialTarget?: InitialImportTarget;
  onClose(): void;
  onPublished(result: PublishSnapshotResult): void;
}) {
  const [step, setStep] = useState<WizardStep>(1);
  const [form, setForm] = useState<ImportWizardState>(() => initialWizardState(initialTarget));
  const [preview, setPreview] = useState<ImportPreviewView | null>(null);
  const [resolutions, setResolutions] = useState<Record<string, string>>({});
  const [skipUnmatched, setSkipUnmatched] = useState(false);
  const [busy, setBusy] = useState<"preview" | "publish" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const staged = useRef<{filePath?: string; previewId?: string} | null>(null);
  const discard = () => {
    const current = staged.current;
    staged.current = null;
    if (current) void api.discard(current).catch(reason => setError(reason.message));
  };
  useEffect(() => { if (open) return discard; }, [open, api]);
  const [issuePage, setIssuePage] = useState(0);

  useEffect(() => {
    if (!open) return;
    setStep(1);
    setFile(null);
    setForm(initialWizardState(initialTarget));
    setPreview(null);
    setResolutions({});
    setSkipUnmatched(false);
    setBusy(null);
    setError(null);
    setConflict(false);
  }, [open, initialTarget?.itemId, initialTarget?.kind, initialTarget?.name]);

  const setField = <K extends keyof ImportWizardState>(key: K, value: ImportWizardState[K]) => {
    setForm(curr => ({ ...curr, [key]: value }));
  };

  const changeKind = (kind: ImportKind) => {
    setForm(curr => ({
      ...curr,
      kind,
      valueCol:
        curr.valueCol === "value" && kind === "strategy_returns"
          ? "return"
          : curr.valueCol === "return" && kind === "signal"
            ? "value"
            : curr.valueCol,
    }));
  };

  const runPreview = async () => {
    discard();
    setBusy("preview");
    setError(null);
    setConflict(false);
    setPreview(null);
    try {
      const request = buildPreviewRequest(form);
      if (form.outsideWorkspace) {
        if (!file) throw new Error(t("Choose the file again."));
        request.filePath = await api.upload(file);
        staged.current = {filePath: request.filePath};
      }
      const result = await api.previewImport(request);
      staged.current = {...staged.current, previewId: result.previewId};
      setIssuePage(0);
      setPreview(result);
      setResolutions({});
      setSkipUnmatched(false);
      if (!initialTarget && !form.name.trim()) {
        setField("name", defaultSnapshotName(form.filePath));
      }
      setStep(3);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(null);
    }
  };

  const publish = async () => {
    if (!preview) return;
    const effectiveName = initialTarget ? undefined : form.name.trim();
    if (!initialTarget && !effectiveName) {
      setError(t("Choose a snapshot name of 1 to 120 characters."));
      return;
    }
    setBusy("publish");
    setError(null);
    setConflict(false);
    try {
      const result = await api.publishImport({
        previewId: preview.previewId,
        ...(initialTarget ? { itemId: initialTarget.itemId } : { name: effectiveName }),
        resolutions,
        skipUnmatched,
        ...(form.note.trim() ? { note: form.note.trim() } : {}),
        outsideWorkspace: form.outsideWorkspace,
      });
      staged.current = null;
      onPublished(result);
    } catch (reason) {
      if (reason instanceof ContractError && reason.code === "conflict") {
        setConflict(true);
      }
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(null);
    }
  };

  const issues = useMemo(
    () => unresolvedImportIssues(preview, resolutions, skipUnmatched),
    [preview, resolutions, skipUnmatched],
  );

  const first = issuePage * 25;
  const uniqueAmbiguous = preview?.ambiguous.slice(first, first + 25) ?? [];
  const startUnmatched = first - (preview?.ambiguous.length ?? 0);
  const uniqueUnmatched = preview?.unmatched.slice(Math.max(0, startUnmatched), Math.max(0, startUnmatched + 25)) ?? [];
  const issueCount = (preview?.ambiguous.length ?? 0) + (preview?.unmatched.length ?? 0);
  const step1Valid = canAdvanceStep1(form);
  const step2Valid = canAdvanceStep2(form);
  const canPublish =
    preview !== null
    && issues.ready
    && !conflict
    && (Boolean(initialTarget) || form.name.trim().length > 0);

  const footer = (
    <div className="lb-wiz-foot">
      {step > 1 && (
        <TxButton
          disabled={busy !== null}
          onClick={() => {
            setError(null);
            setConflict(false);
            discard();
            setStep(step === 3 ? 2 : 1);
          }}
        >
          {t("Back")}
        </TxButton>
      )}
      <span className="lb-sp" />
      <TxButton disabled={busy !== null} onClick={onClose}>
        {t("Cancel")}
      </TxButton>
      {step === 1 && (
        <TxButton variant="primary" disabled={!step1Valid} onClick={() => { setError(null); setStep(2); }}>
          {t("Next")}
        </TxButton>
      )}
      {step === 2 && (
        <TxButton
          variant="primary"
          disabled={!step2Valid || busy !== null}
          loading={busy === "preview"}
          onClick={() => void runPreview()}
        >
          {t("Preview import")}
        </TxButton>
      )}
      {step === 3 && (
        <>
          {conflict && (
            <TxButton
              variant="primary"
              disabled={busy !== null}
              loading={busy === "preview"}
              onClick={() => void runPreview()}
            >
              {t("Re-run preview")}
            </TxButton>
          )}
          <TxButton
            variant="primary"
            disabled={!canPublish || busy !== null}
            loading={busy === "publish"}
            onClick={() => void publish()}
          >
            {initialTarget ? t("Import new version") : t("Import")}
          </TxButton>
        </>
      )}
    </div>
  );

  return (
    <TxDialog
      open={open}
      size="standard"
      onOpenChange={next => {
        if (!next && busy === null) onClose();
      }}
      title={
        initialTarget
          ? t("Import new version · {name}", { name: initialTarget.name })
          : t("Import CSV / Parquet snapshot")
      }
      footer={footer}
    >
      <div className="lb-wiz">
        <div className="lb-wiz-steps" aria-label={t("Import steps")}>
          <span className="lb-wiz-step" data-active={step === 1 ? "true" : undefined}>
            {t("1. File & columns")}
          </span>
          <span className="lb-t4">·</span>
          <span className="lb-wiz-step" data-active={step === 2 ? "true" : undefined}>
            {t("2. Timing & metadata")}
          </span>
          <span className="lb-t4">·</span>
          <span className="lb-wiz-step" data-active={step === 3 ? "true" : undefined}>
            {t("3. Preview & publish")}
          </span>
        </div>

        {error && (
          <div className="lb-wiz-error" role="alert">
            <span>{error}</span>
          </div>
        )}

        {step === 1 && (
          <div className="lb-wiz-body">
            <TxField label={t("Snapshot type")}>
              <TxSegmented
                label={t("Snapshot type")}
                value={form.kind}
                onChange={v => {
                  if (!initialTarget) changeKind(v as ImportKind);
                }}
                options={[
                  { value: "signal", label: t("Signal scores") },
                  { value: "strategy_returns", label: t("Strategy daily returns") },
                ]}
              />
            </TxField>

            <TxField label={t("File location")}>
              <div className="lb-wiz-loc">
                <TxSegmented
                  label={t("File location")}
                  value={form.outsideWorkspace ? "desktop" : "workspace"}
                  onChange={v => {setFile(null); setForm(prev => ({...prev, outsideWorkspace: v === "desktop", filePath: ""}));}}
                  options={[
                    { value: "workspace", label: t("Workspace file") },
                    { value: "desktop", label: t("Desktop local file") },
                  ]}
                />
                <TxInput ref={fileInput} type="file" hidden accept=".csv,.parquet" onChange={e => {
                  const chosen = e.target.files?.[0];
                  if (!chosen) return;
                  setFile(chosen);
                  setForm(prev => ({...prev, outsideWorkspace: true, filePath: chosen.name,
                    name: prev.name || defaultSnapshotName(chosen.name)}));
                  e.target.value = "";
                }}/>
                <TxButton size="sm" variant="quiet" onClick={() => fileInput.current?.click()}>
                  <TxIcon name="folder" />
                  {t("Choose local file…")}
                </TxButton>
              </div>
            </TxField>

            <TxField
              label={t("File path")}
              hint={
                form.outsideWorkspace
                  ? t("Choose a CSV or Parquet file.")
                  : t("Relative to the current workspace directory (.csv or .parquet).")
              }
            >
              <TxInput
                readOnly={form.outsideWorkspace}
                aria-label={t("File path")}
                placeholder={form.outsideWorkspace ? "C:\\data\\signals.parquet" : "data/signals.csv"} // i18n-ignore
                value={form.filePath}
                onChange={e => setField("filePath", e.target.value)}
              />
            </TxField>

            <div className="lb-wiz-cols">
              <TxField label={t("Date column")}>
                <TxInput
                  aria-label={t("Date column")}
                  value={form.dateCol}
                  onChange={e => setField("dateCol", e.target.value)}
                />
              </TxField>
              {form.kind === "signal" && (
                <TxField label={t("Symbol column")}>
                  <TxInput
                    aria-label={t("Symbol column")}
                    value={form.symbolCol}
                    onChange={e => setField("symbolCol", e.target.value)}
                  />
                </TxField>
              )}
              <TxField label={t("Value column")}>
                <TxInput
                  aria-label={t("Value column")}
                  value={form.valueCol}
                  onChange={e => setField("valueCol", e.target.value)}
                />
              </TxField>
              <TxField label={t("Field column (optional)")}>
                <TxInput
                  aria-label={t("Field column (optional)")}
                  placeholder={t("Optional")}
                  value={form.fieldCol}
                  onChange={e => setField("fieldCol", e.target.value)}
                />
              </TxField>
              {form.kind === "signal" && <TxField label={t("Expiry column (optional)")}>
                <TxInput
                  aria-label={t("Expiry column (optional)")}
                  placeholder={t("First decision only if omitted")}
                  value={form.validUntilCol}
                  onChange={e => setField("validUntilCol", e.target.value)}
                />
              </TxField>}
              <TxField label={t("availableAt column (optional)")}>
                <TxInput
                  aria-label={t("availableAt column (optional)")}
                  placeholder={t("Optional ISO-8601 timestamp")}
                  value={form.availableAtCol}
                  onChange={e => setField("availableAtCol", e.target.value)}
                />
              </TxField>
            </div>
          </div>
        )}

        {step === 2 && (
          <div className="lb-wiz-body">
            {!form.availableAtCol.trim() ? (
              <TxField
                label={t("Availability timestamp")}
                hint={t("Missing availableAt never defaults to UTC midnight; pick closeAt unless scores are known before open.")}
              >
                <TxSegmented
                  label={t("Availability timestamp")}
                  value={form.timingRule}
                  onChange={v => setField("timingRule", v as "closeAt" | "openAt")}
                  options={[
                    { value: "closeAt", label: t("Market close (closeAt)") },
                    { value: "openAt", label: t("Market open (openAt)") },
                  ]}
                />
              </TxField>
            ) : (
              <p className="lb-t3 lb-wiz-note">
                {t("Using explicit timestamps from column {col}.", { col: form.availableAtCol.trim() })}
              </p>
            )}

            <TxField label={t("Non-trading days")}>
              <TxSegmented
                label={t("Non-trading days")}
                value={form.nonTradingDay}
                onChange={v => setField("nonTradingDay", v as "previous_close" | "error")}
                options={[
                  { value: "previous_close", label: t("Align to previous close") },
                  { value: "error", label: t("Error") },
                ]}
              />
            </TxField>

            {form.kind === "strategy_returns" && (
              <div className="lb-wiz-cols">
                <TxField label={t("Currency")}>
                  <TxInput
                    aria-label={t("Currency")}
                    placeholder="USD"
                    value={form.currency}
                    onChange={e => setField("currency", e.target.value)}
                  />
                </TxField>
                <TxField label={t("Calendar")}>
                  <TxSelect
                    aria-label={t("Calendar")}
                    value={form.calendarId}
                    onChange={e => setField("calendarId", e.target.value)}
                  >
                    <option value="XNYS">XNYS (US)</option>
                    <option value="XSHG">XSHG (CN)</option>
                    <option value="XHKG">XHKG (HK)</option>
                    <option value="XTAI">XTAI (TW)</option>
                    <option value="24_7">{t("24_7 (Crypto)")}</option>
                    <option value="FX_24_5">FX_24_5 (FX)</option>
                  </TxSelect>
                </TxField>
                <div className="lb-wiz-check">
                  <TxCheckbox
                    checked={form.netOfCost}
                    onCheckedChange={checked => setField("netOfCost", checked)}
                    label={t("Returns are net of trading costs")}
                  />
                </div>
              </div>
            )}

            <div className="lb-wiz-cols">
              <TxField label={t("Market hint (optional)")}>
                <TxSelect
                  aria-label={t("Market hint (optional)")}
                  value={form.marketHint}
                  onChange={e => setField("marketHint", e.target.value)}
                >
                  <option value="">{t("Auto")}</option>
                  <option value="US">US</option>
                  <option value="CN">CN</option>
                  <option value="HK">HK</option>
                  <option value="TW">TW</option>
                  <option value="CRYPTO">CRYPTO</option>
                </TxSelect>
              </TxField>
              <TxField label={t("Timezone (optional)")}>
                <TxInput
                  aria-label={t("Timezone (optional)")}
                  placeholder="Asia/Shanghai / America/New_York / UTC" // i18n-ignore
                  value={form.timezone}
                  onChange={e => setField("timezone", e.target.value)}
                />
              </TxField>
            </div>
          </div>
        )}

        {step === 3 && preview && (
          <div className="lb-wiz-body">
            <div className="lb-panel lb-wiz-summary">
              <div>
                <span className="lb-t3">{t("Rows")}</span>
                <b className="lb-num">{nf(preview.counts.rows, 0)}</b>
              </div>
              <div>
                <span className="lb-t3">{t("Period")}</span>
                <b className="lb-num">{`${preview.counts.start} – ${preview.counts.end}`}</b>
              </div>
              <div>
                <span className="lb-t3">{t("Calendar")}</span>
                <b className="lb-num">{preview.counts.calendarId}</b>
              </div>
              {preview.kind === "signal" && (
                <>
                  <div>
                    <span className="lb-t3">{t("Matched")}</span>
                    <b className="lb-num">{nf(preview.counts.matched, 0)}</b>
                  </div>
                  <div>
                    <span className="lb-t3">{t("Ambiguous")}</span>
                    <b className={preview.counts.ambiguous > 0 ? "lb-num lb-block" : "lb-num"}>
                      {nf(preview.counts.ambiguous, 0)}
                    </b>
                  </div>
                  <div>
                    <span className="lb-t3">{t("Unmatched")}</span>
                    <b className={preview.counts.unmatched > 0 ? "lb-num lb-warn" : "lb-num"}>
                      {nf(preview.counts.unmatched, 0)}
                    </b>
                  </div>
                </>
              )}
              {preview.counts.nonTradingAligned > 0 && (
                <div>
                  <span className="lb-t3">{t("Aligned dates")}</span>
                  <b className="lb-num">{nf(preview.counts.nonTradingAligned, 0)}</b>
                </div>
              )}
            </div>

            {issueCount > 25 && <div className="lb-pager">
              <TxButton size="sm" disabled={issuePage === 0} onClick={() => setIssuePage(p => p - 1)}>{t("Previous")}</TxButton>
              <span>{first + 1}–{Math.min(first + 25, issueCount)} / {issueCount}</span>
              <TxButton size="sm" disabled={first + 25 >= issueCount} onClick={() => setIssuePage(p => p + 1)}>{t("Next")}</TxButton>
            </div>}
            {uniqueAmbiguous.length > 0 && (
              <section className="lb-wiz-sec">
                <h4>{t("Resolve ambiguous symbols ({count})", { count: uniqueAmbiguous.length })}</h4>
                <div className="lb-panel lb-wiz-tblwrap">
                  <TxTable>
                    <thead>
                      <tr>
                        <TxTh>{t("Date")}</TxTh>
                        <TxTh>{t("Symbol")}</TxTh>
                        <TxTh>{t("Instrument")}</TxTh>
                      </tr>
                    </thead>
                    <tbody>
                      {uniqueAmbiguous.map(row => (
                        <tr key={row.rowKey}>
                          <TxTd className="lb-num lb-t3">{row.date}</TxTd>
                          <TxTd className="lb-num lb-strong">{row.input}</TxTd>
                          <TxTd>
                            <TxSelect
                              aria-label={t("Resolve {symbol}", { symbol: row.input })}
                              value={resolutions[row.rowKey!] ?? ""}
                              onChange={e => {
                                const val = e.target.value;
                                setResolutions(curr => {
                                  const next = { ...curr };
                                  if (val) next[row.rowKey!] = val;
                                  else delete next[row.rowKey!];
                                  return next;
                                });
                              }}
                            >
                              <option value="">{t("Choose instrument…")}</option>
                              <option value="skip">{t("Skip this row")}</option>
                              {row.candidates.map(cand => (
                                <option key={cand.instrumentId} value={cand.instrumentId}>
                                  {cand.displaySymbol || cand.instrumentId}{cand.venueId ? ` · ${cand.venueId}` : ""}
                                  {cand.name ? ` · ${cand.name}` : ""}
                                </option>
                              ))}
                            </TxSelect>
                          </TxTd>
                        </tr>
                      ))}
                    </tbody>
                  </TxTable>
                </div>
              </section>
            )}

            {uniqueUnmatched.length > 0 && (
              <section className="lb-wiz-sec">
                <div className="lb-wiz-sec-head">
                  <h4>{t("Unmatched symbols ({count})", { count: uniqueUnmatched.length })}</h4>
                  <TxCheckbox
                    checked={skipUnmatched}
                    onCheckedChange={setSkipUnmatched}
                    label={t("Skip unmatched symbols")}
                  />
                </div>
                <div className="lb-panel lb-wiz-tblwrap">
                  <TxTable>
                    <thead>
                      <tr>
                        <TxTh>{t("Date")}</TxTh>
                        <TxTh>{t("Symbol")}</TxTh>
                        <TxTh>{t("Override instrument ID (optional)")}</TxTh>
                      </tr>
                    </thead>
                    <tbody>
                      {uniqueUnmatched.map(row => (
                        <tr key={row.rowKey}>
                          <TxTd className="lb-num lb-t3">{row.date}</TxTd>
                          <TxTd className="lb-num lb-strong">{row.input}</TxTd>
                          <TxTd>
                            <TxInput
                              aria-label={t("Instrument ID for {symbol}", { symbol: row.input })}
                              placeholder={t("Optional instrumentId")}
                              value={resolutions[row.rowKey!] ?? ""}
                              onChange={e => {
                                const val = e.target.value.trim();
                                setResolutions(curr => {
                                  const next = { ...curr };
                                  if (val) next[row.rowKey!] = val;
                                  else delete next[row.rowKey!];
                                  return next;
                                });
                              }}
                            />
                          </TxTd>
                        </tr>
                      ))}
                    </tbody>
                  </TxTable>
                </div>
              </section>
            )}

            {preview.matched.length > 0 && (
              <section className="lb-wiz-sec">
                <h4>{t("Matched sample ({count})", { count: preview.counts.matched })}</h4>
                <div className="lb-panel lb-wiz-tblwrap">
                  <TxTable>
                    <thead>
                      <tr>
                        <TxTh>{t("Date")}</TxTh>
                        <TxTh>{t("Input")}</TxTh>
                        <TxTh>{t("Display symbol")}</TxTh>
                        <TxTh>{t("Instrument ID")}</TxTh>
                      </tr>
                    </thead>
                    <tbody>
                      {preview.matched.slice(0, 12).map((row, idx) => (
                        <tr key={`${row.date}-${row.input}-${idx}`}>
                          <TxTd className="lb-num lb-t3">{row.date}</TxTd>
                          <TxTd className="lb-num">{row.input}</TxTd>
                          <TxTd className="lb-num lb-strong">{row.displaySymbol ?? row.input}</TxTd>
                          <TxTd className="lb-num lb-t3">{row.instrumentId}</TxTd>
                        </tr>
                      ))}
                    </tbody>
                  </TxTable>
                </div>
              </section>
            )}

            <div className="lb-wiz-cols">
              {!initialTarget && (
                <TxField label={t("Snapshot name")}>
                  <TxInput
                    aria-label={t("Snapshot name")}
                    value={form.name}
                    onChange={e => setField("name", e.target.value)}
                  />
                </TxField>
              )}
              <TxField label={t("Note (optional)")}>
                <TxInput
                  aria-label={t("Note (optional)")}
                  placeholder={t("Optional release note")}
                  value={form.note}
                  onChange={e => setField("note", e.target.value)}
                />
              </TxField>
            </div>
          </div>
        )}
      </div>
    </TxDialog>
  );
}
