/* Unified paid / usage-billed fetch confirmation view (`market.fetch_confirm`).
   Reused across Market's Get Data & Library tabs, Chart silent-402 remedies, and Quant backtest prep. */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ContractError, TxButton, TxDialog, TxInput, TxProgress, type ModuleContext } from "@talyx/sdk";
import { createClient, type ContractTypes } from "../public/ts/types";
import { t } from "./i18n";
import { errorText, formatBytes, marketCall, type FetchInput } from "./panel/data";
import { formatDuration } from "./board/dataPanelShared";

export interface FetchConfirmProps {
  request?: Record<string, unknown>;
  requests?: Record<string, unknown>[];
  freeRequests?: Record<string, unknown>[];
  jobId?: string;
  sourceId?: string;
  paidSources?: string[];
  title?: string;
}

export interface FetchConfirmCompleted {
  jobIds?: string[];
  rows?: number;
  bytes?: number;
}

export interface FetchConfirmFailed {
  code: string;
  message: string;
}

export interface AggregatedEstimate {
  estimatedCostUsd: number | null;
  estimatedBytes: number;
  estimatedDownloadBytes: number | null;
  freeBytes: number;
  estimatedSeconds: number | null;
  paidSources: string[];
  items: number;
  failures: { target: string; kind: string; message: string }[];
  hasFreeSplit: boolean;
  batchCosts: (number | null)[];
}

export interface ResumeJobSummary {
  done: number;
  total: number;
  bytes: number;
  remainingSeries: number;
  interruption?: string | null;
}

export function formatUsd(amount: number): string {
  if (!Number.isFinite(amount)) return "$0.00";
  if (amount > 0 && amount < 0.01) return `$${amount.toFixed(4)}`;
  return `$${amount.toFixed(2)}`;
}

export function suggestedMaxCostInput(cost: number | null): string {
  if (cost == null || !Number.isFinite(cost) || cost < 0) return "";
  if (cost > 0 && cost < 0.01) return cost.toFixed(4);
  return cost.toFixed(2);
}

export function parseMaxCostUsd(raw: string): { value: number | null; error: string | null } {
  const trimmed = raw.trim();
  if (!trimmed) return { value: null, error: null };
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || parsed < 0) {
    return { value: null, error: t("Max cost must be a non-negative number") };
  }
  return { value: parsed, error: null };
}

export function extractCostExceededDetails(error: unknown): {
  isCostExceeded: boolean;
  estimatedCostUsd: number | null;
  allowedMaxCostUsd: number | null;
} {
  if (!error || typeof error !== "object") {
    return { isCostExceeded: false, estimatedCostUsd: null, allowedMaxCostUsd: null };
  }
  const errObj = error as { code?: unknown; value?: { details?: unknown }; details?: unknown };
  if (errObj.code !== "cost_exceeded") {
    return { isCostExceeded: false, estimatedCostUsd: null, allowedMaxCostUsd: null };
  }
  const rawDet = error instanceof ContractError ? error.value.details : (errObj.value?.details ?? errObj.details);
  const det = rawDet && typeof rawDet === "object" ? (rawDet as Record<string, unknown>) : {};
  const est = typeof det.estimatedCostUsd === "number" && Number.isFinite(det.estimatedCostUsd)
    ? det.estimatedCostUsd : null;
  const allowed = typeof det.allowedMaxCostUsd === "number" && Number.isFinite(det.allowedMaxCostUsd)
    ? det.allowedMaxCostUsd : null;
  return { isCostExceeded: true, estimatedCostUsd: est, allowedMaxCostUsd: allowed };
}

function errorCodeOf(error: unknown): string {
  if (error && typeof error === "object" && "code" in error && typeof (error as { code?: unknown }).code === "string") {
    return (error as { code: string }).code;
  }
  return "fetch_failed";
}

export function normalizeConfirmBatches(props: FetchConfirmProps): {
  paidRequests: Record<string, unknown>[];
  freeRequests: Record<string, unknown>[];
} {
  const paidRequests = Array.isArray(props.requests) && props.requests.length > 0
    ? props.requests
    : props.request
      ? [props.request]
      : [];
  const freeRequests = Array.isArray(props.freeRequests) ? props.freeRequests : [];
  return { paidRequests, freeRequests };
}

/** Query live cost & size estimates across paid and optional free batches (never conflating disk `freeBytes` with free-portion bytes). */
export async function estimateConfirmBatches(
  ctx: ModuleContext,
  paidRequests: readonly Record<string, unknown>[],
  freeRequests: readonly Record<string, unknown>[],
  hints: { paidSources?: string[]; sourceId?: string },
): Promise<AggregatedEstimate> {
  const client = createClient(ctx);
  let totalCost: number | null = null;
  let totalBytes = 0;
  let totalDownloadBytes = 0;
  let hasDownloadBytes = false;
  let totalFreeBytes = 0;
  let totalSeconds: number | null = null;
  let totalItems = 0;
  const sourceSet = new Set<string>(hints.paidSources ?? []);
  const failures: { target: string; kind: string; message: string }[] = [];
  const batchCosts: (number | null)[] = [];

  for (const req of paidRequests) {
    const res = await client.estimate_fetch({
      ...req,
      billing: "paid",
      includeCost: true,
    } as ContractTypes["estimate_fetch"]["input"]);
    totalBytes += res.estimatedBytes ?? 0;
    if (res.estimatedDownloadBytes != null) {
      totalDownloadBytes += res.estimatedDownloadBytes;
      hasDownloadBytes = true;
    } else {
      totalDownloadBytes += res.estimatedBytes ?? 0;
    }
    totalItems += res.items ?? 0;
    if (res.estimatedSeconds != null) totalSeconds = (totalSeconds ?? 0) + res.estimatedSeconds;
    const batchCost = res.estimatedCostUsd != null && Number.isFinite(res.estimatedCostUsd) ? res.estimatedCostUsd : null;
    batchCosts.push(batchCost);
    if (batchCost != null) totalCost = (totalCost ?? 0) + batchCost;
    for (const s of res.paidSources ?? []) if (s) sourceSet.add(s);
    for (const f of res.failures ?? []) failures.push({ target: f.target, kind: f.kind, message: f.problem.message });
  }

  for (const req of freeRequests) {
    const res = await client.estimate_fetch({
      ...req,
      billing: "free",
      includeCost: false,
    } as ContractTypes["estimate_fetch"]["input"]);
    totalFreeBytes += res.estimatedBytes ?? 0;
    totalItems += res.items ?? 0;
    if (res.estimatedSeconds != null) totalSeconds = (totalSeconds ?? 0) + res.estimatedSeconds;
  }

  if (sourceSet.size === 0 && hints.sourceId) sourceSet.add(hints.sourceId);

  return {
    estimatedCostUsd: totalCost,
    estimatedBytes: totalBytes,
    estimatedDownloadBytes: hasDownloadBytes ? totalDownloadBytes : null,
    freeBytes: totalFreeBytes,
    estimatedSeconds: totalSeconds,
    paidSources: [...sourceSet],
    items: totalItems,
    failures,
    hasFreeSplit: freeRequests.length > 0,
    batchCosts,
  };
}

export interface BatchExecutionState {
  freeDone: number;
  paidDone: number;
  spentBudgetUsd?: number;
  jobIds: string[];
  rows: number;
  bytes: number;
}

const roundBudgetFloor = (amount: number): number => Math.max(0, Math.floor(amount * 1e6 + 1e-9) / 1e6);

/** Allocate remaining user `maxCostUsd` budget across remaining paid batches so the sum never exceeds total `maxCostUsd`. */
export function allocateBatchCostCeilings(
  totalMaxCostUsd: number | null,
  remainingBatchCosts: readonly (number | null)[],
  spentBudgetUsd = 0,
): (number | null)[] {
  const count = remainingBatchCosts.length;
  if (count === 0) return [];
  if (totalMaxCostUsd == null) return remainingBatchCosts.map(() => null);
  const remainingBudget = Math.max(0, Number((totalMaxCostUsd - Math.max(0, spentBudgetUsd)).toFixed(6)));
  if (count === 1) return [remainingBudget];

  const knownIndices: number[] = [];
  const unknownIndices: number[] = [];
  let knownSum = 0;
  for (let i = 0; i < count; i += 1) {
    const c = remainingBatchCosts[i];
    if (c != null && Number.isFinite(c) && c >= 0) {
      knownIndices.push(i);
      knownSum += c;
    } else {
      unknownIndices.push(i);
    }
  }

  const out = new Array<number>(count).fill(0);
  if (unknownIndices.length === 0 && knownSum > 0) {
    let allocated = 0;
    for (let i = 0; i < count - 1; i += 1) {
      const share = roundBudgetFloor(remainingBudget * ((remainingBatchCosts[i] ?? 0) / knownSum));
      out[i] = share;
      allocated += share;
    }
    out[count - 1] = Math.max(0, Number((remainingBudget - allocated).toFixed(6)));
    return out;
  }

  if (knownIndices.length > 0 && knownSum > 0 && unknownIndices.length > 0) {
    if (knownSum <= remainingBudget) {
      let allocated = 0;
      for (const idx of knownIndices) {
        const share = roundBudgetFloor(remainingBatchCosts[idx] ?? 0);
        out[idx] = share;
        allocated += share;
      }
      const leftover = Math.max(0, Number((remainingBudget - allocated).toFixed(6)));
      let unknownAllocated = 0;
      for (let j = 0; j < unknownIndices.length - 1; j += 1) {
        const share = roundBudgetFloor(leftover / unknownIndices.length);
        out[unknownIndices[j]!] = share;
        unknownAllocated += share;
      }
      out[unknownIndices[unknownIndices.length - 1]!] = Math.max(0, Number((leftover - unknownAllocated).toFixed(6)));
      return out;
    }
    let allocated = 0;
    for (let j = 0; j < knownIndices.length - 1; j += 1) {
      const idx = knownIndices[j]!;
      const share = roundBudgetFloor(remainingBudget * ((remainingBatchCosts[idx] ?? 0) / knownSum));
      out[idx] = share;
      allocated += share;
    }
    out[knownIndices[knownIndices.length - 1]!] = Math.max(0, Number((remainingBudget - allocated).toFixed(6)));
    return out;
  }

  let allocated = 0;
  for (let i = 0; i < count - 1; i += 1) {
    const share = roundBudgetFloor(remainingBudget / count);
    out[i] = share;
    allocated += share;
  }
  out[count - 1] = Math.max(0, Number((remainingBudget - allocated).toFixed(6)));
  return out;
}

/** Execute free then paid batches, skipping batches already completed before a `cost_exceeded` retry. */
export async function runConfirmBatches(
  ctx: ModuleContext,
  freeRequests: readonly Record<string, unknown>[],
  paidRequests: readonly Record<string, unknown>[],
  maxCostUsd: number | null,
  signal: AbortSignal,
  state: BatchExecutionState,
  onProgress: (progress: { done: number; total: number; label: string }) => void,
  batchCosts: readonly (number | null)[] = [],
): Promise<FetchConfirmCompleted> {
  const totalBatches = freeRequests.length + paidRequests.length;
  for (let i = state.freeDone; i < freeRequests.length; i += 1) {
    onProgress({ done: state.freeDone + state.paidDone, total: totalBatches, label: t("Downloading free data…") });
    const out = await marketCall(ctx, "fetch", { ...freeRequests[i], billing: "free" } as FetchInput, signal);
    state.freeDone = i + 1;
    if (out.jobId) state.jobIds.push(out.jobId);
    if (typeof out.rows === "number") state.rows += out.rows;
    if (typeof out.bytes === "number") state.bytes += out.bytes;
  }
  const startPaidIdx = state.paidDone;
  const remainingCosts = paidRequests.slice(startPaidIdx).map((_, offset) => batchCosts[startPaidIdx + offset] ?? null);
  const perBatchCeilings = allocateBatchCostCeilings(maxCostUsd, remainingCosts, state.spentBudgetUsd ?? 0);
  for (let i = startPaidIdx; i < paidRequests.length; i += 1) {
    onProgress({ done: state.freeDone + state.paidDone, total: totalBatches, label: t("Downloading usage-billed data…") });
    const batchMaxCostUsd = perBatchCeilings[i - startPaidIdx];
    const out = await marketCall(
      ctx,
      "fetch",
      { ...paidRequests[i], billing: "paid", ...(batchMaxCostUsd != null ? { maxCostUsd: batchMaxCostUsd } : {}) } as FetchInput,
      signal,
    );
    state.paidDone = i + 1;
    if (batchMaxCostUsd != null) {
      state.spentBudgetUsd = Number(((state.spentBudgetUsd ?? 0) + batchMaxCostUsd).toFixed(6));
    }
    if (out.jobId) state.jobIds.push(out.jobId);
    if (typeof out.rows === "number") state.rows += out.rows;
    if (typeof out.bytes === "number") state.bytes += out.bytes;
  }
  onProgress({ done: totalBatches, total: totalBatches, label: t("Done") });
  return { jobIds: [...state.jobIds], rows: state.rows, bytes: state.bytes };
}

function FetchConfirmSummary({
  estimate,
  isResumeMode,
  resumeJobSummary,
}: {
  estimate: AggregatedEstimate | null;
  isResumeMode: boolean;
  resumeJobSummary: ResumeJobSummary | null;
}) {
  const showDualBytes = Boolean(
    estimate?.estimatedDownloadBytes != null
    && estimate.estimatedDownloadBytes > 0
    && estimate.estimatedDownloadBytes !== estimate.estimatedBytes,
  );
  return (
    <div className="market-fc-rows">
      {estimate && estimate.paidSources.length > 0 && (
        <div className="market-fc-row">
          <span>{t("Source")}</span>
          <span>{estimate.paidSources.join(", ")}</span>
        </div>
      )}
      {isResumeMode && resumeJobSummary && (
        <div className="market-fc-row">
          <span>{t("Progress")}</span>
          <span className="tx-num">{resumeJobSummary.done} / {resumeJobSummary.total}</span>
        </div>
      )}
      <div className="market-fc-row">
        <span>{t("Estimated cost")}</span>
        <span className="tx-num market-fc-cost">
          {estimate?.estimatedCostUsd != null ? formatUsd(estimate.estimatedCostUsd) : t("Metered by source")}
        </span>
      </div>
      {estimate?.hasFreeSplit && estimate.freeBytes > 0 && (
        <div className="market-fc-row">
          <span>{t("Free portion")}</span>
          <span className="tx-num">{formatBytes(estimate.freeBytes)}</span>
        </div>
      )}
      {showDualBytes && estimate?.estimatedDownloadBytes != null && (
        <div className="market-fc-row">
          <span>{t("Download traffic")}</span>
          <span className="tx-num">{formatBytes(estimate.estimatedDownloadBytes)}</span>
        </div>
      )}
      {estimate && estimate.estimatedBytes > 0 && (
        <div className="market-fc-row">
          <span>{showDualBytes ? t("On-disk size") : t("Estimated size")}</span>
          <span className="tx-num">{formatBytes(estimate.estimatedBytes)}</span>
        </div>
      )}
      {estimate?.estimatedSeconds != null && (
        <div className="market-fc-row">
          <span>{t("Estimated time")}</span>
          <span className="tx-num">{formatDuration(estimate.estimatedSeconds)}</span>
        </div>
      )}
    </div>
  );
}

export async function loadResumeEstimate(
  ctx: ModuleContext,
  jobId: string,
  hints: { paidSources?: string[]; sourceId?: string },
): Promise<{ summary: ResumeJobSummary | null; estimate: AggregatedEstimate; maxCostInput: string }> {
  const res = await createClient(ctx).downloads({ operation: { op: "inspect_resume", jobId } });
  if (!("remainingSeries" in res)) {
    throw new Error(t("Unexpected resume inspection response"));
  }
  const sourceSet = new Set<string>(res.paidSources ?? []);
  if (sourceSet.size === 0) {
    for (const s of hints.paidSources ?? []) if (s) sourceSet.add(s);
    if (sourceSet.size === 0 && hints.sourceId) sourceSet.add(hints.sourceId);
  }
  const estimatedCostUsd = res.estimatedCostUsd != null && Number.isFinite(res.estimatedCostUsd)
    ? res.estimatedCostUsd
    : null;
  const suggestedCeiling = estimatedCostUsd ?? (res.maxCostUsd != null && Number.isFinite(res.maxCostUsd) ? res.maxCostUsd : null);
  return {
    summary: {
      done: res.done,
      total: res.total,
      bytes: res.remainingBytes,
      remainingSeries: res.remainingSeries,
      interruption: res.interruption ?? null,
    },
    maxCostInput: suggestedMaxCostInput(suggestedCeiling),
    estimate: {
      estimatedCostUsd,
      estimatedBytes: res.remainingBytes,
      estimatedDownloadBytes: res.remainingDownloadBytes ?? null,
      freeBytes: 0,
      estimatedSeconds: res.estimatedSeconds ?? null,
      paidSources: [...sourceSet],
      items: res.remainingSeries,
      failures: [],
      hasFreeSplit: false,
      batchCosts: [estimatedCostUsd],
    },
  };
}

function FetchConfirmBody({
  loading,
  estimate,
  isResumeMode,
  resumeJobSummary,
  maxCostInput,
  submitting,
  ceilingError,
  costExceededNote,
  progress,
  problem,
  onMaxCostChange,
}: {
  loading: boolean;
  estimate: AggregatedEstimate | null;
  isResumeMode: boolean;
  resumeJobSummary: ResumeJobSummary | null;
  maxCostInput: string;
  submitting: boolean;
  ceilingError: string | null;
  costExceededNote: string | null;
  progress: { done: number; total: number; label: string } | null;
  problem: string | null;
  onMaxCostChange: (value: string) => void;
}) {
  return (
    <div className="market-fc-body">
      {loading ? (
        <TxProgress value={null} label={t("Checking live cost…")} />
      ) : (
        <>
          <FetchConfirmSummary estimate={estimate} isResumeMode={isResumeMode} resumeJobSummary={resumeJobSummary} />
          <div className="market-fc-limit">
            <div className="market-fc-limit-head">
              <label className="market-fc-limit-label" htmlFor="market-fc-max-cost">{t("Max cost ceiling (USD)")}</label>
              <span className="market-fc-limit-hint">{t("Verified before billing (+10% tolerance)")}</span>
            </div>
            <TxInput
              id="market-fc-max-cost"
              type="number"
              numeric
              min="0"
              step="0.01"
              disabled={submitting}
              value={maxCostInput}
              placeholder={t("No ceiling")}
              onChange={e => onMaxCostChange(e.target.value)}
            />
            {ceilingError && <span className="market-fc-err">{ceilingError}</span>}
          </div>
          {costExceededNote && <div className="market-fc-warn" role="status"><span>{costExceededNote}</span></div>}
          {estimate && estimate.failures.length > 0 && (
            <div className="market-fc-warn" role="status">
              {estimate.failures.slice(0, 3).map((f, idx) => (
                <span key={`${f.target}-${f.kind}-${idx}`}>{f.target} · {f.kind}: {f.message}</span>
              ))}
            </div>
          )}
          {progress && <TxProgress value={progress.total > 0 ? (progress.done / progress.total) * 100 : null} label={progress.label} />}
          {problem && <div className="market-fc-err" role="alert">{problem}</div>}
        </>
      )}
    </div>
  );
}

interface FetchConfirmViewProps {
  ctx: ModuleContext;
  props: FetchConfirmProps;
  onCompleted: (payload: FetchConfirmCompleted) => void;
  onCancelled: () => void;
  onFailed: (payload: FetchConfirmFailed) => void;
}

export async function resumeDownloadJob(
  ctx: ModuleContext,
  jobId: string,
  maxCostUsd: number | null | undefined,
  onProgress: (next: { done: number; total: number; label: string }) => void,
): Promise<FetchConfirmCompleted> {
  onProgress({ done: 0, total: 1, label: t("Resuming download…") });
  await createClient(ctx).downloads({
    operation: { op: "resume_paid", jobId, ...(maxCostUsd != null ? { maxCostUsd } : {}) },
  });
  onProgress({ done: 1, total: 1, label: t("Done") });
  return { jobIds: [jobId] };
}

function computeCostExceededUpdate(
  prev: AggregatedEstimate | null,
  isResumeMode: boolean,
  paidRequestCount: number,
  state: BatchExecutionState,
  estimatedCostUsd: number,
): { nextEstimate: AggregatedEstimate | null; updatedTotal: number } {
  const failedIdx = state.paidDone;
  const spent = state.spentBudgetUsd ?? 0;
  const nextBatchCosts = [...(prev?.batchCosts ?? Array.from({ length: paidRequestCount }, () => null))];
  if (!isResumeMode && failedIdx < nextBatchCosts.length) {
    nextBatchCosts[failedIdx] = estimatedCostUsd;
  }
  const remainingEst = isResumeMode
    ? estimatedCostUsd
    : nextBatchCosts.slice(failedIdx).reduce<number>((sum, c) => sum + (c ?? 0), 0);
  const updatedTotal = Number((spent + remainingEst).toFixed(6));
  const nextEstimate = prev ? { ...prev, estimatedCostUsd: updatedTotal, batchCosts: nextBatchCosts } : prev;
  return { nextEstimate, updatedTotal };
}

function FetchConfirmFooter({
  submitting,
  isResumeMode,
  canConfirm,
  onCancel,
  onBackground,
  onConfirm,
}: {
  submitting: boolean;
  isResumeMode: boolean;
  canConfirm: boolean;
  onCancel: () => void;
  onBackground: () => void;
  onConfirm: () => void;
}) {
  return (
    <>
      <TxButton size="sm" variant="quiet" onClick={onCancel}>
        <span>{submitting ? t("Stop & cancel") : t("Cancel")}</span>
      </TxButton>
      {submitting && !isResumeMode && (
        <TxButton size="sm" variant="default" onClick={onBackground}>
          <span>{t("Run in background")}</span>
        </TxButton>
      )}
      <TxButton size="sm" variant="primary" loading={submitting} disabled={!canConfirm} onClick={onConfirm}>
        <span>{isResumeMode ? t("Confirm resume") : t("Confirm download")}</span>
      </TxButton>
    </>
  );
}

function handleConfirmFailure(
  err: unknown,
  estimate: AggregatedEstimate | null,
  isResumeMode: boolean,
  paidCount: number,
  batchState: BatchExecutionState,
  callbacks: {
    onCancelled: () => void;
    onFailed: (error: { code: string; message: string }) => void;
    setEstimate: (next: AggregatedEstimate | null) => void;
    setMaxCostInput: (val: string) => void;
    setCostExceededNote: (note: string | null) => void;
    setProblem: (msg: string | null) => void;
  },
): void {
  if (err instanceof DOMException && err.name === "AbortError") {
    callbacks.onCancelled();
    return;
  }
  const exceeded = extractCostExceededDetails(err);
  if (exceeded.isCostExceeded) {
    if (exceeded.estimatedCostUsd != null) {
      const { nextEstimate, updatedTotal } = computeCostExceededUpdate(
        estimate,
        isResumeMode,
        paidCount,
        batchState,
        exceeded.estimatedCostUsd,
      );
      callbacks.setEstimate(nextEstimate);
      callbacks.setMaxCostInput(suggestedMaxCostInput(updatedTotal));
      callbacks.setCostExceededNote(
        t("Latest estimate is {cost}, exceeding your previous ceiling. Review and confirm again.", {
          cost: formatUsd(updatedTotal),
        }),
      );
    } else {
      callbacks.setCostExceededNote(errorText(err));
    }
    return;
  }
  const msg = errorText(err);
  callbacks.setProblem(msg);
  callbacks.onFailed({ code: errorCodeOf(err), message: msg });
}

function runEstimateLoad(
  ctx: ModuleContext,
  isResumeMode: boolean,
  props: FetchConfirmProps,
  paidRequests: readonly Record<string, unknown>[],
  freeRequests: readonly Record<string, unknown>[],
): Promise<{
  summary: ResumeJobSummary | null;
  estimate: AggregatedEstimate | null;
  maxCostInput: string;
  problem: string | null;
}> {
  if (isResumeMode && props.jobId) {
    return loadResumeEstimate(ctx, props.jobId, props).then(loaded => ({
      summary: loaded.summary,
      estimate: loaded.estimate,
      maxCostInput: loaded.maxCostInput,
      problem: null,
    }));
  }
  if (paidRequests.length === 0) {
    return Promise.resolve({
      summary: null,
      estimate: null,
      maxCostInput: "",
      problem: t("No fetch request was provided"),
    });
  }
  return estimateConfirmBatches(ctx, paidRequests, freeRequests, props).then(next => ({
    summary: null,
    estimate: next,
    maxCostInput: suggestedMaxCostInput(next.estimatedCostUsd),
    problem: null,
  }));
}

export function FetchConfirmView({ ctx, props, onCompleted, onCancelled, onFailed }: FetchConfirmViewProps) {
  const { paidRequests, freeRequests } = useMemo(() => normalizeConfirmBatches(props), [props]);
  const isResumeMode = Boolean(props.jobId) && paidRequests.length === 0;

  const [loading, setLoading] = useState(true);
  const [estimate, setEstimate] = useState<AggregatedEstimate | null>(null);
  const [resumeJobSummary, setResumeJobSummary] = useState<ResumeJobSummary | null>(null);
  const [maxCostInput, setMaxCostInput] = useState("");
  const [costExceededNote, setCostExceededNote] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [progress, setProgress] = useState<{ done: number; total: number; label: string } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const backgroundedRef = useRef(false);
  const mountedRef = useRef(true);
  const batchStateRef = useRef<BatchExecutionState>({ freeDone: 0, paidDone: 0, spentBudgetUsd: 0, jobIds: [], rows: 0, bytes: 0 });

  const loadEstimate = useCallback(async () => {
    setLoading(true);
    setProblem(null);
    setCostExceededNote(null);
    batchStateRef.current = { freeDone: 0, paidDone: 0, spentBudgetUsd: 0, jobIds: [], rows: 0, bytes: 0 };
    try {
      const res = await runEstimateLoad(ctx, isResumeMode, props, paidRequests, freeRequests);
      if (res.summary !== null) setResumeJobSummary(res.summary);
      setEstimate(res.estimate);
      if (res.maxCostInput) setMaxCostInput(res.maxCostInput);
      if (res.problem) setProblem(res.problem);
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [ctx, isResumeMode, props.jobId, props.paidSources, props.sourceId, paidRequests, freeRequests]);

  useEffect(() => {
    mountedRef.current = true;
    void loadEstimate();
    return () => {
      mountedRef.current = false;
      if (!backgroundedRef.current) abortRef.current?.abort();
    };
  }, [loadEstimate]);

  const parsedCeiling = parseMaxCostUsd(maxCostInput);

  const handleConfirm = async () => {
    if (submitting || loading) return;
    if (parsedCeiling.error) { setProblem(parsedCeiling.error); return; }
    const maxCostUsd = parsedCeiling.value;
    const ac = new AbortController();
    abortRef.current = ac;
    backgroundedRef.current = false;
    setSubmitting(true);
    setProblem(null);
    setCostExceededNote(null);

    const safeSetProgress = (next: { done: number; total: number; label: string } | null) => {
      if (mountedRef.current) setProgress(next);
    };

    try {
      const completed = isResumeMode && props.jobId
        ? await resumeDownloadJob(ctx, props.jobId, maxCostUsd, safeSetProgress)
        : await runConfirmBatches(
            ctx,
            freeRequests,
            paidRequests,
            maxCostUsd,
            ac.signal,
            batchStateRef.current,
            safeSetProgress,
            estimate?.batchCosts ?? [],
          );
      // Always notify caller on completion (including backgrounded jobs) so Chart retries & Library refreshes automatically.
      onCompleted(completed);
    } catch (err) {
      if (backgroundedRef.current || !mountedRef.current) return;
      handleConfirmFailure(err, estimate, isResumeMode, paidRequests.length, batchStateRef.current, {
        onCancelled,
        onFailed,
        setEstimate,
        setMaxCostInput,
        setCostExceededNote,
        setProblem,
      });
    } finally {
      if (mountedRef.current) {
        setSubmitting(false);
        setProgress(null);
      }
      abortRef.current = null;
    }
  };

  const handleCancel = () => {
    if (submitting) {
      backgroundedRef.current = false;
      abortRef.current?.abort();
      return;
    }
    onCancelled();
  };

  const handleBackground = () => {
    if (!submitting) return;
    backgroundedRef.current = true;
    onCancelled();
  };

  const dialogTitle = props.title || (isResumeMode ? t("Resume usage-billed download") : t("Confirm usage-billed download"));
  const canConfirm = !loading && !submitting && !parsedCeiling.error && (isResumeMode || paidRequests.length > 0);

  return (
    <TxDialog
      open
      onOpenChange={next => { if (!next) handleCancel(); }}
      title={dialogTitle}
      size="compact"
      footer={
        <FetchConfirmFooter
          submitting={submitting}
          isResumeMode={isResumeMode}
          canConfirm={canConfirm}
          onCancel={handleCancel}
          onBackground={handleBackground}
          onConfirm={() => void handleConfirm()}
        />
      }
    >
      <FetchConfirmBody
        loading={loading}
        estimate={estimate}
        isResumeMode={isResumeMode}
        resumeJobSummary={resumeJobSummary}
        maxCostInput={maxCostInput}
        submitting={submitting}
        ceilingError={parsedCeiling.error}
        costExceededNote={costExceededNote}
        progress={progress}
        problem={problem}
        onMaxCostChange={val => { setMaxCostInput(val); setProblem(null); }}
      />
    </TxDialog>
  );
}
