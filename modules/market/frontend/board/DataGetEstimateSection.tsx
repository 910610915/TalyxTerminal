/* Market Data panel · Get data tab · Date range, source override, live estimate, depth conflicts,
   download CTA, and inline task progress section. */
import { TxButton, TxIcon, TxInput, TxProgress, TxSelect } from "@talyx/sdk";
import type { ContractTypes } from "../../public/ts/types";
import { formatUsd } from "../FetchConfirmView";
import { t } from "../i18n";
import { dateOfNs, formatBytes, type Task } from "../panel/data";
import {
  dateDaysAgo,
  dateYearsAgo,
  effectiveSourceRole,
  formatDuration,
  sourceRoleLabel,
  type DepthConflict,
  type DepthConflictOption,
  type LiveSourceRow,
} from "./dataPanelShared";
import { DownloadJobCard } from "./DownloadJobCard";

export interface DatePreset {
  id: string;
  label: string;
  value: string;
}

export function buildDatePresets(): DatePreset[] {
  return [
    { id: "7d", label: t("7D"), value: dateDaysAgo(7) },
    { id: "30d", label: t("30D"), value: dateDaysAgo(30) },
    { id: "90d", label: t("90D"), value: dateDaysAgo(90) },
    { id: "1y", label: t("1Y"), value: dateYearsAgo(1) },
    { id: "5y", label: t("5Y"), value: dateYearsAgo(5) },
    { id: "max", label: t("Max"), value: "" },
  ];
}

export type EstimateFailureItem = NonNullable<ContractTypes["estimate_fetch"]["output"]["failures"]>[number];

type FinancialsCoverageRow = LiveSourceRow["coverage"][number] & {
  pointInTime?: boolean | null;
  statutoryLag?: boolean | null;
  completeness?: "full" | "partial" | null;
};

/** Format concise source override dropdown labels, distinguishing PIT filing-date modes for financials. */
export function formatSourceOverrideOptionLabel(src: LiveSourceRow, financialsSelected: boolean): string {
  const name = t(src.source.name);
  if (financialsSelected) {
    const finCov = src.coverage.find(c => c.kind === "financials") as FinancialsCoverageRow | undefined;
    if (finCov) {
      if (finCov.statutoryLag && !finCov.pointInTime) {
        return `${name} (${t("Full statements, statutory lag")})`;
      }
      if (finCov.pointInTime && finCov.completeness === "partial") {
        return `${name} (${t("Real filing dates")})`;
      }
      if (finCov.pointInTime) {
        return `${name} (${t("Full statements, real filing dates")}${src.usageBilled ? ` · ${t("Usage-billed")}` : ""})`;
      }
    }
  }
  return `${name} (${sourceRoleLabel(effectiveSourceRole(src))}${src.usageBilled ? ` · ${t("Usage-billed")}` : ""})`;
}

/** True when US financials are selected and SEC EDGAR is missing its required contact e-mail. */
export function needsSecContactEmailHint(params: {
  sources: readonly LiveSourceRow[];
  scopeHints: readonly string[];
  financialsSelected: boolean;
  sourceOverride: string;
  financialsSourceId?: string | null;
}): boolean {
  const { sources, scopeHints, financialsSelected, sourceOverride, financialsSourceId } = params;
  if (!financialsSelected) return false;
  const touchesUs = scopeHints.some(h => h.toUpperCase() === "US") || financialsSourceId === "sec";
  if (!touchesUs) return false;
  if (sourceOverride && sourceOverride !== "sec") return false;
  const sec = sources.find(s => s.source.sourceId === "sec");
  if (!sec || effectiveSourceRole(sec) === "disabled") return false;
  const rawEmail = sec.settings?.values?.contactEmail;
  const email = typeof rawEmail === "string" ? rawEmail.trim() : "";
  const missingEmail = sec.state === "not_configured" || !email.includes("@");
  if (!missingEmail) return false;
  if (!sourceOverride) {
    const hasConfiguredAlt = sources.some(s => (
      s.source.sourceId !== "sec"
      && effectiveSourceRole(s) !== "disabled"
      && s.state !== "not_configured"
      && (s.credentials !== "required" || Boolean(s.keyConfigured))
      && s.coverage.some(c => c.kind === "financials" && (c.scope.markets ?? []).some(m => m.toUpperCase() === "US"))
    ));
    if (hasConfiguredAlt) return false;
  }
  return true;
}

export interface DataGetEstimateSectionProps {
  startDate: string;
  endDate: string;
  dateRangeValid: boolean;
  onStartDateChange: (next: string) => void;
  onEndDateChange: (next: string) => void;
  onApplyDatePreset: (startValue: string, todayStr: string) => void;
  overrideSourceChoices: readonly LiveSourceRow[];
  sourceOverride: string;
  onSourceOverrideChange: (next: string) => void;
  financialsSelected?: boolean;
  showSecEmailHint?: boolean;
  onOpenSecSettings?: () => void;
  targetSummaryLabel: string;
  estimate: ContractTypes["estimate_fetch"]["output"] | null;
  estimating: boolean;
  resolvingScreen: boolean;
  disk: { drive: string; free: number } | null;
  depthConflicts: readonly DepthConflict[];
  onApplyDepthConflictOption: (conflict: DepthConflict, opt: DepthConflictOption) => void;
  screenEmpty: boolean;
  estimateError: string | null;
  estimateWarnings: readonly EstimateFailureItem[];
  problem: string | null;
  busy: boolean;
  canStartHistory: boolean;
  effectiveCount: number | null;
  onStartDownload: () => void;
  inlineDownloadTasks: readonly Task[];
  downloadSubmitted: boolean;
  onViewLibrary: () => void;
  onControlJob: (op: "cancel" | "resume" | "retry_failed", jobId: string, billing?: "free" | "paid") => void;
}

export function DataGetEstimateSection({
  startDate,
  endDate,
  dateRangeValid,
  onStartDateChange,
  onEndDateChange,
  onApplyDatePreset,
  overrideSourceChoices,
  sourceOverride,
  onSourceOverrideChange,
  financialsSelected = false,
  showSecEmailHint = false,
  onOpenSecSettings,
  targetSummaryLabel,
  estimate,
  estimating,
  resolvingScreen,
  disk,
  depthConflicts,
  onApplyDepthConflictOption,
  screenEmpty,
  estimateError,
  estimateWarnings,
  problem,
  busy,
  canStartHistory,
  effectiveCount,
  onStartDownload,
  inlineDownloadTasks,
  downloadSubmitted,
  onViewLibrary,
  onControlJob,
}: DataGetEstimateSectionProps) {
  const datePresets = buildDatePresets();
  const todayStr = dateDaysAgo(0);
  const showSeparateTraffic = Boolean(
    estimate?.estimatedDownloadBytes != null
      && estimate.estimatedDownloadBytes > 0
      && estimate.estimatedDownloadBytes !== estimate.estimatedBytes,
  );

  return (
    <div className="mkb-dp-section">
      <div className="mkb-h"><h3>{t("Date range")}</h3></div>
      <div className="mkb-dp-range-wrap">
        <div className="mkb-dp-presets">
          {datePresets.map(p => (
            <TxButton
              key={p.id}
              size="sm"
              variant={(!endDate || endDate === todayStr) && startDate === p.value ? "default" : "quiet"}
              onClick={() => onApplyDatePreset(p.value, todayStr)}
            >
              <span>{p.label}</span>
            </TxButton>
          ))}
        </div>
        <div className="mkb-dp-period-row">
          <TxInput
            type="date"
            className="mkb-num"
            value={startDate}
            onChange={e => onStartDateChange(e.target.value)}
            aria-label={t("From")}
          />
          <span>→</span>
          <TxInput
            type="date"
            className="mkb-num"
            value={endDate}
            onChange={e => onEndDateChange(e.target.value)}
            aria-label={t("To")}
          />
        </div>
      </div>
      {overrideSourceChoices.length > 1 && (
        <div className="mkb-dp-source-override">
          <label className="mkb-dp-cfg-label" htmlFor="mkb-dp-get-src">{t("Source for this fetch")}</label>
          <TxSelect
            id="mkb-dp-get-src"
            aria-label={t("Source for this fetch")}
            value={sourceOverride}
            onChange={e => onSourceOverrideChange(e.target.value)}
          >
            <option value="">{t("Auto (by source role)")}</option>
            {overrideSourceChoices.map(src => (
              <option key={src.source.sourceId} value={src.source.sourceId}>
                {formatSourceOverrideOptionLabel(src, financialsSelected)}
              </option>
            ))}
          </TxSelect>
        </div>
      )}
      {showSecEmailHint && (
        <div className="mkb-dp-source-override" role="status" data-testid="sec-email-hint">
          <span className="mkb-dp-role-note">
            {t("SEC EDGAR requires a contact e-mail before downloading US financials.")}
          </span>
          {onOpenSecSettings && (
            <TxButton size="sm" variant="quiet" onClick={onOpenSecSettings}>
              <span>{t("SEC settings")}</span>
            </TxButton>
          )}
        </div>
      )}
      {!dateRangeValid && (
        <div className="mkb-fail"><span className="mkb-fixing">{t("Start date must be on or before end date")}</span></div>
      )}

      <div className="mkb-dp-est-card">
        <div className="mkb-dp-est-row">
          <span>{t("Target")}</span>
          <span className="mkb-dp-est-target" title={targetSummaryLabel}>{targetSummaryLabel}</span>
        </div>
        {showSeparateTraffic && (
          <div className="mkb-dp-est-row">
            <span>{t("Download traffic")}</span>
            <span className="mkb-num">{(estimating || resolvingScreen) ? t("Estimating…") : formatBytes(estimate!.estimatedDownloadBytes!)}</span>
          </div>
        )}
        <div className="mkb-dp-est-row">
          <span>{showSeparateTraffic ? t("On-disk size") : t("Estimated size")}</span>
          <span className="mkb-num">{(estimating || resolvingScreen) ? t("Estimating…") : estimate ? formatBytes(estimate.estimatedBytes) : "—"}</span>
        </div>
        <div className="mkb-dp-est-row">
          <span>{t("Free on disk")}</span>
          <span className="mkb-num">{disk ? formatBytes(disk.free) : "—"}</span>
        </div>
        <div className="mkb-dp-est-row">
          <span>{t("Estimated time")}</span>
          <span className="mkb-num">{(estimating || resolvingScreen) ? t("Estimating…") : estimate?.estimatedSeconds != null ? formatDuration(estimate.estimatedSeconds) : "—"}</span>
        </div>
        {(estimate?.estimatedCostUsd != null || estimate?.paidRequired) && (
          <div className="mkb-dp-est-row">
            <span>{t("Estimated cost")}</span>
            <span className="mkb-num">
              {estimate.estimatedCostUsd != null
                ? formatUsd(estimate.estimatedCostUsd)
                : t("Calculated on confirm")}
            </span>
          </div>
        )}
      </div>

      {depthConflicts.length > 0 && (
        <div className="mkb-dp-conflict" role="status">
          <span className="mkb-dp-warn-title">{t("Source history depth conflict")}</span>
          {depthConflicts.slice(0, 3).map((c, idx) => (
            <div key={`${c.instrumentId}-${c.kind}-${c.timeframe ?? ""}-${idx}`} className="mkb-dp-conflict-item">
              <span className="mkb-dp-warn-item">
                {t("{symbol}: {preferred} starts on {date}, while {deeper} covers earlier history. Downloading without choosing starts from {date}.", {
                  symbol: c.symbol,
                  preferred: t(c.preferredSource.name),
                  date: dateOfNs(c.preferredSource.earliest),
                  deeper: t(c.deeperSource.name),
                })}
              </span>
              <div className="mkb-dp-conflict-acts">
                {c.options.map(opt => (
                  <TxButton
                    key={opt.id}
                    size="sm"
                    variant={opt.id === "keep_preferred_trim_start" ? "default" : "quiet"}
                    onClick={() => onApplyDepthConflictOption(c, opt)}
                  >
                    <span>
                      {opt.id === "keep_preferred_trim_start"
                        ? t("Keep {source} (start from {date})", { source: t(c.preferredSource.name), date: dateOfNs(opt.start) })
                        : opt.id === "use_deeper_free"
                          ? t("Use {source} for full range", { source: t(c.deeperSource.name) })
                          : opt.label}
                    </span>
                  </TxButton>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}

      {screenEmpty && <div className="mkb-dp-warn" role="status">
        <span className="mkb-dp-warn-item">{t("No instruments match this screen")}</span>
      </div>}
      {estimateError && <div className="mkb-fail"><span className="mkb-fixing">{estimateError}</span></div>}
      {estimateWarnings.length > 0 && <div className="mkb-dp-warn" role="status">
        <span className="mkb-dp-warn-title">{t("Some kinds cannot be downloaded")}</span>
        {estimateWarnings.map((f, idx) => (
          <span key={`${f.kind}-${idx}`} className="mkb-dp-warn-item">{f.problem.message}</span>
        ))}
      </div>}
      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}

      <div className="mkb-dp-cta">
        <TxButton variant="primary" loading={busy} disabled={!canStartHistory} onClick={onStartDownload}>
          <TxIcon name="download" />
          <span>{effectiveCount != null && effectiveCount > 0 ? t("Download ({n})", { n: effectiveCount }) : t("Start download")}</span>
        </TxButton>
      </div>

      {(inlineDownloadTasks.length > 0 || downloadSubmitted) && (
        <div className="mkb-dp-inline-jobs">
          <div className="mkb-dp-inline-jobs-head">
            <span>{t("Download tasks")}</span>
            <TxButton size="sm" variant="quiet" onClick={onViewLibrary}>
              <span>{t("View in Library")}</span>
            </TxButton>
          </div>
          {inlineDownloadTasks.length === 0 ? (
            <TxProgress value={null} label={t("Starting download…")} />
          ) : inlineDownloadTasks.map(task => (
            <DownloadJobCard
              key={task.id}
              task={task}
              showCancelWhenDone={false}
              onControl={(op, id, billing) => onControlJob(op, id, billing)}
            />
          ))}
        </div>
      )}
    </div>
  );
}
