/* Shared in-place pre-run interactive interceptors for Strategy, Signal, and Allocation runs & analyses:
   1. Usage-billed 402 (`payment_required`) -> mounts single platform `market.fetch_confirm` view -> auto-reruns
   2. High-tier source start-depth conflict (`source_depth_conflict`) -> 2-choice dialog -> auto-reruns
   3. Real Tick coverage gap (`tick_coverage_gap`, Strategy) -> 3 explicit exits (auto-fill / shrink start / switch back)
   4. Pure Tick large Sweep / Walk-Forward workload confirmation (recommends 500–1000 ms throttle without forcing it) */
import { ContractError, ModuleView, TxButton, TxDialog, type Json, type ModuleContext } from "@talyx/sdk";
import { t } from "../i18n";
import type { DataSettings } from "../objects";
import { nf } from "./format";
import type { TickWorkloadEstimate } from "../strategy/capabilities";
export { usePrecheckController, useRunPrecheck, type PrecheckControllerState } from "./useRunPrecheck";

export interface PaymentRequiredIntercept {
  kind: "payment_required";
  message: string;
  props: Record<string, unknown>;
}

export interface DepthConflictItem {
  symbol: string;
  preferredSourceId: string;
  preferredSourceName: string;
  preferredEarliestDate: string | null;
  deeperSourceId: string;
  deeperSourceName: string;
}

export interface SourceDepthConflictIntercept {
  kind: "source_depth_conflict";
  message: string;
  conflicts: DepthConflictItem[];
  suggestedStart: string | null;
  deeperSourceId: string | null;
  deeperSourceName: string | null;
  preferredSourceName: string | null;
}

export interface TickGapItem {
  instrumentId: string;
  symbol: string;
  reason: string;
  coveredStart: string | null;
  coveredEnd: string | null;
}

export type TickGapExitId =
  | "fill_missing_ticks"
  | "shrink_start"
  | "switch_to_bars_or_magnifier"
  | "truncate_to_archive";

export interface TickCoverageGapIntercept {
  kind: "tick_coverage_gap";
  message: string;
  eventMode: "quotes" | "trades";
  suggestedStart: string | null;
  suggestedEnd?: string | null;
  slowTailWarning?: string | null;
  gaps: TickGapItem[];
}

export interface FinancialsFillTooLargeIntercept {
  kind: "financials_fill_too_large";
  message: string;
  estimatedSeconds: number;
  limitSeconds: number;
  symbolCount: number;
}

export type PrecheckIntercept =
  | PaymentRequiredIntercept
  | SourceDepthConflictIntercept
  | TickCoverageGapIntercept
  | FinancialsFillTooLargeIntercept;

export interface RunPrecheckOverrides {
  source?: string;
  depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
  autoFillFinancials?: boolean;
}

function nsToIsoDate(raw: unknown): string | null {
  if (raw == null) return null;
  if (typeof raw === "string" && /^\d{4}-\d{2}-\d{2}/.test(raw)) return raw.slice(0, 10);
  const num = typeof raw === "number" ? raw : Number(raw);
  if (!Number.isFinite(num) || num <= 0) return null;
  const ms = num > 1e14 ? Math.floor(num / 1e6) : num;
  return new Date(ms).toISOString().slice(0, 10);
}

/** Ensure `paidSources` is passed straight through as canonical `string[]` to `market.fetch_confirm`. */
export function normalizeFetchConfirmProps(rawProps: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { ...rawProps };
  if (Array.isArray(rawProps.paidSources)) {
    out.paidSources = rawProps.paidSources.filter((item): item is string => typeof item === "string" && item.length > 0);
  }
  return out;
}

function extractErrorParts(reason: unknown): { code: string; message: string; details: Record<string, unknown> | null } | null {
  if (reason instanceof ContractError) {
    const details = reason.value.details && typeof reason.value.details === "object"
      ? (reason.value.details as Record<string, unknown>)
      : null;
    return { code: reason.code, message: reason.message, details };
  }
  if (reason && typeof reason === "object") {
    const rec = reason as Record<string, unknown>;
    const val = (rec.value && typeof rec.value === "object" ? rec.value : rec) as Record<string, unknown>;
    const code = typeof val.code === "string" ? val.code : typeof rec.code === "string" ? rec.code : "";
    const message = typeof val.message === "string" ? val.message : typeof rec.message === "string" ? rec.message : "";
    const details = val.details && typeof val.details === "object" ? (val.details as Record<string, unknown>) : null;
    if (code) return { code, message, details };
  }
  return null;
}

/** Detect whether a `start_run` or `analyze_run` rejection is one of the 4 recoverable pre-run intercepts. */
export function parsePrecheckIntercept(reason: unknown): PrecheckIntercept | null {
  const parts = extractErrorParts(reason);
  if (!parts) return null;
  const { code, message, details } = parts;
  const detailCode = typeof details?.code === "string" ? details.code : "";

  if (code === "payment_required" || detailCode === "payment_required") {
    const remedy = details?.remedy && typeof details.remedy === "object"
      ? (details.remedy as Record<string, unknown>)
      : null;
    const rawProps = remedy?.props && typeof remedy.props === "object"
      ? (remedy.props as Record<string, unknown>)
      : details?.requests
        ? {
            requests: details.requests,
            ...(details.freeRequests ? { freeRequests: details.freeRequests } : {}),
            ...(details.paidSources ? { paidSources: details.paidSources } : {}),
          }
        : null;
    if (!rawProps) return null;
    return {
      kind: "payment_required",
      message,
      props: normalizeFetchConfirmProps(rawProps),
    };
  }

  if (detailCode === "source_depth_conflict" || (code === "conflict" && Array.isArray(details?.conflicts))) {
    const rawList = Array.isArray(details?.conflicts) ? (details!.conflicts as Record<string, unknown>[]) : [];
    const conflicts: DepthConflictItem[] = rawList.map(item => {
      const pref = (item.preferredSource && typeof item.preferredSource === "object" ? item.preferredSource : {}) as Record<string, unknown>;
      const deeper = (item.deeperSource && typeof item.deeperSource === "object" ? item.deeperSource : {}) as Record<string, unknown>;
      return {
        symbol: String(item.symbol ?? item.instrumentId ?? ""),
        preferredSourceId: String(pref.sourceId ?? ""),
        preferredSourceName: String(pref.name ?? pref.sourceId ?? ""),
        preferredEarliestDate: nsToIsoDate(pref.earliest),
        deeperSourceId: String(deeper.sourceId ?? ""),
        deeperSourceName: String(deeper.name ?? deeper.sourceId ?? ""),
      };
    });
    const dates = conflicts.map(c => c.preferredEarliestDate).filter((d): d is string => Boolean(d)).sort();
    const suggestedStart = dates.length > 0 ? dates[dates.length - 1] : null;
    const first = conflicts[0];
    return {
      kind: "source_depth_conflict",
      message,
      conflicts,
      suggestedStart,
      deeperSourceId: first?.deeperSourceId || null,
      deeperSourceName: first?.deeperSourceName || null,
      preferredSourceName: first?.preferredSourceName || null,
    };
  }

  if (detailCode === "tick_coverage_gap") {
    const rawGaps = Array.isArray(details?.gaps) ? (details!.gaps as Record<string, unknown>[]) : [];
    const gaps: TickGapItem[] = rawGaps.map(g => ({
      instrumentId: String(g.instrumentId ?? ""),
      symbol: String(g.symbol ?? g.instrumentId ?? ""),
      reason: String(g.reason ?? "missing_local_ticks"),
      coveredStart: typeof g.coveredStart === "string" ? g.coveredStart : null,
      coveredEnd: typeof g.coveredEnd === "string" ? g.coveredEnd : null,
    }));
    const eventMode = details?.eventMode === "trades" ? "trades" : "quotes";
    const suggestedStart = typeof details?.suggestedStart === "string" ? details.suggestedStart : null;
    const suggestedEnd = typeof details?.suggestedEnd === "string" && details.suggestedEnd ? details.suggestedEnd : null;
    const slowTailWarning = typeof details?.slowTailWarning === "string" && details.slowTailWarning ? details.slowTailWarning : null;
    return {
      kind: "tick_coverage_gap",
      message,
      eventMode,
      suggestedStart,
      ...(suggestedEnd ? { suggestedEnd } : {}),
      ...(slowTailWarning ? { slowTailWarning } : {}),
      gaps,
    };
  }

  if (code === "fill_too_large" || detailCode === "financials_fill_too_large") {
    const estimatedSeconds = typeof details?.estimatedSeconds === "number" ? details.estimatedSeconds : Number(details?.estimatedSeconds ?? 0);
    const limitSeconds = typeof details?.limitSeconds === "number" ? details.limitSeconds : 60;
    const rawReqs = Array.isArray(details?.financialRequests) ? (details!.financialRequests as Record<string, unknown>[]) : [];
    const inferredCount = new Set(
      rawReqs.flatMap(req => (Array.isArray(req.symbols) ? req.symbols.map(String) : [])),
    ).size;
    const symbolCount = typeof details?.symbolCount === "number" ? details.symbolCount : inferredCount;
    return {
      kind: "financials_fill_too_large",
      message,
      estimatedSeconds: Number.isFinite(estimatedSeconds) ? estimatedSeconds : 0,
      limitSeconds: Number.isFinite(limitSeconds) ? limitSeconds : 60,
      symbolCount,
    };
  }

  return null;
}

export function withShrunkStart(data: DataSettings, suggestedStart: string): DataSettings {
  const rec = data as Record<string, unknown>;
  return {
    ...rec,
    since: suggestedStart,
    freezeId: null,
    ...("start" in rec ? { start: null } : {}),
  } as unknown as DataSettings;
}

export function withTruncatedEnd(data: DataSettings, suggestedEnd: string): DataSettings {
  const rec = data as Record<string, unknown>;
  return {
    ...rec,
    until: suggestedEnd,
    freezeId: null,
    ...("end" in rec ? { end: null } : {}),
  } as unknown as DataSettings;
}

function DepthConflictDialog({
  intercept,
  busy,
  onClose,
  onResolve,
}: {
  intercept: SourceDepthConflictIntercept;
  busy: boolean;
  onClose(): void;
  onResolve(choice: "shrink_start_keep_preferred" | "use_deeper_free_source", intercept: SourceDepthConflictIntercept): void;
}) {
  const prefName = intercept.preferredSourceName || t("preferred source");
  const deeperName = intercept.deeperSourceName || t("deeper free source");
  return (
    <TxDialog
      open
      onOpenChange={open => { if (!open && !busy) onClose(); }}
      title={t("Source history depth conflict")}
      size="compact"
      footer={
        <>
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton size="sm" disabled={busy} onClick={() => onResolve("use_deeper_free_source", intercept)}>
            {t("Use {source} for full range", { source: deeperName })}
          </TxButton>
          <TxButton size="sm" variant="primary" disabled={busy} onClick={() => onResolve("shrink_start_keep_preferred", intercept)}>
            {intercept.suggestedStart
              ? t("Keep {source} from {date}", { source: prefName, date: intercept.suggestedStart })
              : t("Keep {source} and trim start", { source: prefName })}
          </TxButton>
        </>
      }
    >
      <div className="qx-intercept-body">
        <p>{intercept.message}</p>
        {intercept.conflicts.length > 0 && (
          <div className="qx-intercept-list">
            {intercept.conflicts.slice(0, 6).map((c, idx) => (
              <div key={`${c.symbol}-${idx}`} className="qx-intercept-row">
                <span>{c.symbol}</span>
                <span className="fx-t3 tx-num">
                  {t("{pref} ({date}) vs {deeper}", {
                    pref: c.preferredSourceName,
                    date: c.preferredEarliestDate ?? "—",
                    deeper: c.deeperSourceName,
                  })}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </TxDialog>
  );
}

function TickGapDialog({
  intercept,
  busy,
  verifyMode = false,
  allowBarFallback = true,
  onClose,
  onResolve,
}: {
  intercept: TickCoverageGapIntercept;
  busy: boolean;
  verifyMode?: boolean;
  allowBarFallback?: boolean;
  onClose(): void;
  onResolve(exitId: TickGapExitId, intercept: TickCoverageGapIntercept): void;
}) {
  return (
    <TxDialog
      open
      onOpenChange={open => { if (!open && !busy) onClose(); }}
      title={t("Real tick coverage incomplete")}
      size="compact"
      footer={
        <>
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
          {!verifyMode && allowBarFallback && (
            <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => onResolve("switch_to_bars_or_magnifier", intercept)}>
              {t("Switch to bars / magnifier")}
            </TxButton>
          )}
          {!verifyMode && intercept.suggestedStart && (
            <TxButton size="sm" disabled={busy} onClick={() => onResolve("shrink_start", intercept)}>
              {t("Start from {date}", { date: intercept.suggestedStart })}
            </TxButton>
          )}
          <TxButton
            size="sm"
            variant={intercept.suggestedEnd ? undefined : "primary"}
            disabled={busy}
            onClick={() => onResolve("fill_missing_ticks", intercept)}
          >
            {t("Fetch missing real ticks")}
          </TxButton>
          {intercept.suggestedEnd && (
            <TxButton size="sm" variant="primary" disabled={busy} onClick={() => onResolve("truncate_to_archive", intercept)}>
              {t("Truncate to {date} (archived)", { date: intercept.suggestedEnd })}
            </TxButton>
          )}
        </>
      }
    >
      <div className="qx-intercept-body">
        <p>{intercept.message}</p>
        {intercept.slowTailWarning && (
          <p className="qx-note2" role="note">{intercept.slowTailWarning}</p>
        )}
        {intercept.gaps.length > 0 && (
          <div className="qx-intercept-list">
            {intercept.gaps.slice(0, 6).map(g => (
              <div key={g.instrumentId || g.symbol} className="qx-intercept-row">
                <span>{g.symbol}</span>
                <span className="fx-t3 tx-num">
                  {g.coveredStart ? t("Available from {date}", { date: g.coveredStart }) : t("No local ticks")}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </TxDialog>
  );
}

function FinancialsFillTooLargeDialog({
  intercept,
  busy,
  onClose,
  onConfirm,
}: {
  intercept: FinancialsFillTooLargeIntercept;
  busy: boolean;
  onClose(): void;
  onConfirm(intercept: FinancialsFillTooLargeIntercept): void;
}) {
  const approxDuration = intercept.estimatedSeconds >= 120
    ? t("{minutes} min", { minutes: nf(intercept.estimatedSeconds / 60, 1) })
    : t("{seconds} s", { seconds: nf(intercept.estimatedSeconds, 0) });
  return (
    <TxDialog
      open
      onOpenChange={open => { if (!open && !busy) onClose(); }}
      title={t("Download financial data in background")}
      size="compact"
      footer={
        <>
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton size="sm" variant="primary" disabled={busy} onClick={() => onConfirm(intercept)}>
            {t("Download & run")}
          </TxButton>
        </>
      }
    >
      <div className="qx-intercept-body">
        <p>
          {intercept.symbolCount > 0
            ? t("Missing financial data for {count} symbols will take about {duration} to download.", {
                count: intercept.symbolCount,
                duration: approxDuration,
              })
            : intercept.message}
        </p>
        <p className="fx-t3">
          {t("The download runs in the background (visible in Market > Data > Get data) and starts this run automatically when complete. Cancelling preserves already-downloaded symbols for resume.")}
        </p>
      </div>
    </TxDialog>
  );
}

export function PrecheckDialogs({
  ctx,
  intercept,
  busy = false,
  verifyMode = false,
  allowBarFallback = true,
  onClose,
  onPaymentCompleted,
  onPaymentFailed,
  onResolveDepthConflict,
  onResolveTickGap,
  onConfirmAutoFillFinancials,
}: {
  ctx: ModuleContext;
  intercept: PrecheckIntercept | null;
  busy?: boolean;
  verifyMode?: boolean;
  allowBarFallback?: boolean;
  onClose(): void;
  onPaymentCompleted(): void;
  onPaymentFailed(message: string): void;
  onResolveDepthConflict(choice: "shrink_start_keep_preferred" | "use_deeper_free_source", intercept: SourceDepthConflictIntercept): void;
  onResolveTickGap?(exitId: TickGapExitId, intercept: TickCoverageGapIntercept): void;
  onConfirmAutoFillFinancials?(intercept: FinancialsFillTooLargeIntercept): void;
}) {
  if (!intercept) return null;
  if (intercept.kind === "payment_required") {
    return (
      <ModuleView
        context={ctx}
        id="market.fetch_confirm"
        props={intercept.props as Json}
        on={{
          completed: () => onPaymentCompleted(),
          cancelled: () => onClose(),
          failed: payload => {
            const msg = payload && typeof payload === "object" && "message" in payload
              ? String((payload as { message?: unknown }).message)
              : t("Paid market data download failed.");
            onPaymentFailed(msg);
          },
        }}
      />
    );
  }
  if (intercept.kind === "source_depth_conflict") {
    return <DepthConflictDialog intercept={intercept} busy={busy} onClose={onClose} onResolve={onResolveDepthConflict} />;
  }
  if (intercept.kind === "financials_fill_too_large") {
    return (
      <FinancialsFillTooLargeDialog
        intercept={intercept}
        busy={busy}
        onClose={onClose}
        onConfirm={onConfirmAutoFillFinancials ?? (() => onClose())}
      />
    );
  }
  return (
    <TickGapDialog
      intercept={intercept}
      busy={busy}
      verifyMode={verifyMode}
      allowBarFallback={allowBarFallback}
      onClose={onClose}
      onResolve={onResolveTickGap ?? (() => onClose())}
    />
  );
}

export function TickSweepConfirmDialog({
  estimate,
  runKindLabel,
  onCancel,
  onRunAsIs,
  onApplyThrottleAndRun,
}: {
  estimate: TickWorkloadEstimate | null;
  runKindLabel: string;
  onCancel(): void;
  onRunAsIs(): void;
  onApplyThrottleAndRun(throttleMs: number): void;
}) {
  if (!estimate) return null;
  const recommended = estimate.recommendedThrottleMs || 500;
  return (
    <TxDialog
      open
      onOpenChange={open => { if (!open) onCancel(); }}
      title={t("Confirm tick {mode}", { mode: runKindLabel })}
      size="compact"
      footer={
        <>
          <TxButton size="sm" variant="quiet" onClick={onCancel}>{t("Cancel")}</TxButton>
          <TxButton size="sm" onClick={onRunAsIs}>{t("Run without throttle")}</TxButton>
          <TxButton size="sm" variant="primary" onClick={() => onApplyThrottleAndRun(recommended)}>
            {t("Use {ms} ms throttle & run", { ms: recommended })}
          </TxButton>
        </>
      }
    >
      <div className="qx-intercept-body">
        <p>
          {t("Estimated ~{callbacks} strategy callbacks across {combos} combinations ({days} days).", {
            callbacks: nf(estimate.estimatedCallbacks, 0),
            combos: estimate.combinations,
            days: estimate.estimatedDays,
          })}
        </p>
        <p className="fx-t3">
          {t("Setting a 500–1000 ms callback throttle speeds up execution 5–10× while keeping 100% full-tick order matching precision.")}
        </p>
      </div>
    </TxDialog>
  );
}
