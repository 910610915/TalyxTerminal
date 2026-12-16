import { useState } from "react";
import { TxButton, TxDialog } from "@talyx/sdk";
import { t } from "../i18n";
import { normalizeDataSettings, universeText, type DataSettings, type ObjectDetail, type Parameter, type ResearchPatch } from "../objects";
import type { Draft } from "./draft";

export interface DraftDiffLine {
  label: string;
  before: string;
  after: string;
}

const KNOWN_LABELS: Record<string, () => string> = {
  lookback: () => t("Lookback"),
  objective: () => t("Objective"),
  risk_measure: () => t("Risk measure"),
  covariance: () => t("Covariance"),
  frequency: () => t("Frequency"),
  currency: () => t("Currency"),
  min_weight: () => t("Min weight"),
  max_weight: () => t("Max weight"),
  group_limits: () => t("Group limit"),
  budget: () => t("Risk budget"),
  max_turnover: () => t("Turnover cap"),
  max_tracking: () => t("Tracking cap"),
  risk_cap: () => t("Risk cap"),
  risk_cap_measure: () => t("Risk cap measure"),
  min_return: () => t("Min return"),
  risk_aversion: () => t("Risk aversion"),
  ew_half_life: () => t("EW half-life"),
  confidence: () => t("Confidence"),
  long_cap: () => t("Long cap"),
  short_cap: () => t("Short cap"),
  net: () => t("Net exposure"),
  benchmark: () => t("Benchmark"),
  risk_free: () => t("Risk-free"),
  risk_free_pct: () => t("Risk-free rate"),
  align: () => t("Align"),
  pool: () => t("Pool"),
  costs: () => t("Costs"),
  capital: () => t("Capital"),
  fill: () => t("Fill at"),
  shorting: () => t("Shorting"),
  maxPosition: () => t("Max position"),
  limitThroughTicks: () => t("Limit orders"),
  "costs.commissionBps": () => t("Commission"),
  "costs.feePct": () => t("Taker fee"),
  "costs.makerPct": () => t("Maker fee"),
  "costs.halfSpreadBps": () => t("Half spread"),
  "costs.halfSpreadAbs": () => t("Half spread, price"),
  "costs.slippageBps": () => t("Slippage"),
  "costs.impact": () => t("Impact"),
  "costs.volumeCapPct": () => t("Volume cap"),
  "costs.marginInterestPct": () => t("Margin interest"),
  "costs.borrowPct": () => t("Borrow"),
  "costs.funding": () => t("Funding"),
  "exchange.leverage": () => t("Leverage"),
  "exchange.liquidation": () => t("Liquidate below maintenance"),
  "exchange.maintenancePct": () => t("Maintenance"),
  "exchange.shortMaintenancePct": () => t("Short maintenance"),
  "exchange.stopTrigger": () => t("Stop trigger"),
  "riskFree.basis": () => t("Risk-free"),
  "riskFree.pct": () => t("Risk-free rate"),
  "benchmark.kind": () => t("Benchmark"),
  "benchmark.symbol": () => t("Benchmark symbol"),
  returnClock: () => t("Return clock"),
  holding: () => t("Holding"),
  delay: () => t("Delay"),
  groups: () => t("Quantiles"),
  costBps: () => t("Trade cost"),
  borrowPct: () => t("Short borrow"),
  extremes: () => t("Extremes"),
  scale: () => t("Scale"),
  neutralize: () => t("Neutralize"),
  algorithm: () => t("Algorithm"),
  featureSet: () => t("Feature set"),
  trainBars: () => t("Train bars"),
  valBars: () => t("Validation bars"),
  testBars: () => t("Test bars"),
  stepBars: () => t("Step bars"),
  expanding: () => t("Expanding training window"),
  weighting: () => t("Weighting"),
  window: () => t("Rolling window"),
  minValidDays: () => t("Min valid periods"),
  negativeIc: () => t("Negative IC"),
  minCoverage: () => t("Min coverage"),
  postScale: () => t("Post-scale"),
  inputs: () => t("Multi-factor inputs"),
};

function labelForKey(key: string, parameters: readonly Parameter[] = []): string {
  const param = parameters.find(item => item.name === key);
  if (param) return param.label;
  if (KNOWN_LABELS[key]) return KNOWN_LABELS[key]();
  const tail = key.split(".").pop() ?? key;
  const words = tail
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/_/g, " ")
    .trim()
    .toLowerCase();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : key;
}

function formatReadableValue(key: string, value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? t("On") : t("Off");
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "—";
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    if (value.length === 0) return t("None");
    if (key === "pool") {
      const names = value
        .map(row => (row && typeof row === "object" ? String((row as Record<string, unknown>).name || (row as Record<string, unknown>).ticker || "") : ""))
        .filter(Boolean);
      return names.length <= 3 ? names.join(", ") : t("{count} items", { count: value.length });
    }
    if (key === "costs") {
      return value
        .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
        .map(row => `${String(row.group ?? "")} ${String(row.bps ?? 0)} ${t("bps")}`)
        .join(", ");
    }
    if (key === "budget") {
      return value
        .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
        .map(row => `${String(row.group ?? "")} ${String(row.share ?? "—")}%`)
        .join(", ");
    }
    if (key === "group_limits") {
      return value
        .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
        .map(row => {
          const min = row.min !== "" && row.min != null ? String(row.min) : "0";
          const max = row.max !== "" && row.max != null ? String(row.max) : "100";
          return `${String(row.group ?? "")} ${min}–${max}%`;
        })
        .join(", ");
    }
    if (value.every(item => typeof item === "string" || typeof item === "number" || typeof item === "boolean")) {
      return value.map(String).join(", ");
    }
    return t("{count} items", { count: value.length });
  }
  if (typeof value === "object") {
    const rec = value as Record<string, unknown>;
    if ("kind" in rec) {
      return rec.kind === "symbol" && rec.symbol ? String(rec.symbol) : String(rec.kind ?? "—");
    }
    if ("basis" in rec) {
      return rec.basis === "fixed" && rec.pct != null ? `${rec.pct}%` : String(rec.basis ?? "—");
    }
    const entries = Object.entries(rec).filter(([, v]) => v !== undefined && v !== null);
    if (!entries.length) return "—";
    return entries.map(([k, v]) => `${labelForKey(k)}: ${formatReadableValue(k, v)}`).join(" · ");
  }
  return String(value);
}

function flattenObject(obj: Record<string, unknown> | undefined, prefix = ""): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (!obj) return out;
  for (const [key, value] of Object.entries(obj)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value !== null && typeof value === "object" && !Array.isArray(value) && key !== "benchmark" && key !== "riskFree") {
      Object.assign(out, flattenObject(value as Record<string, unknown>, path));
    } else {
      out[path] = value;
    }
  }
  return out;
}

const MODE_LABELS: Record<string, string> = {
  formula: t("Formula"),
  multi_factor: t("Multi-factor"),
  tabular_ml: t("Tabular ML"),
  standard: t("Standard"),
  code: t("Code"),
};

const PRICE_ADJ_LABELS: Record<string, string> = {
  split_dividend: t("Split & dividend"),
  split: t("Split only"),
  raw: t("Raw"),
};

function dataRangeText(data: DataSettings | undefined): string {
  const norm = data ? normalizeDataSettings(data) : undefined;
  if (!norm?.since && !norm?.until) return "—";
  const until = norm.until === "latest" ? t("latest") : (norm.until ?? "—");
  return `${norm.since ?? "—"} – ${until}`;
}

export function pendingDraftLines(base: ObjectDetail | null | undefined, patch: ResearchPatch | null | undefined): DraftDiffLine[] {
  if (!patch) return [];
  const lines: DraftDiffLine[] = [];
  const paramsMeta = base?.parameters ?? [];

  if (patch.mode !== undefined && patch.mode !== (base?.mode ?? base?.settings.mode)) {
    const beforeRaw = String(base?.mode ?? base?.settings.mode ?? "");
    const afterRaw = String(patch.mode);
    lines.push({
      label: t("Mode"),
      before: (beforeRaw && Object.hasOwn(MODE_LABELS, beforeRaw) ? MODE_LABELS[beforeRaw] : beforeRaw) || "—",
      after: Object.hasOwn(MODE_LABELS, afterRaw) ? MODE_LABELS[afterRaw] : afterRaw,
    });
  }
  if (patch.formula !== undefined && patch.formula !== (base?.settings.formula ?? "")) {
    lines.push({
      label: t("Formula"),
      before: base?.settings.formula || "—",
      after: patch.formula || "—",
    });
  }
  if (patch.universeCode !== undefined) {
    lines.push({
      label: t("Rule in the code"),
      before: t("Saved code"),
      after: t("Edited code"),
    });
  }
  if (patch.data) {
    const beforeData = base?.settings.data;
    const beforeUniv = beforeData ? universeText(beforeData, null) ?? "—" : "—";
    const afterUniv = universeText(patch.data, null) ?? "—";
    if (beforeUniv !== afterUniv) {
      lines.push({ label: t("Universe"), before: beforeUniv, after: afterUniv });
    }
    if (patch.data.timeframe !== undefined && patch.data.timeframe !== beforeData?.timeframe) {
      lines.push({ label: t("Interval"), before: beforeData?.timeframe ?? "—", after: patch.data.timeframe ?? "—" });
    }
    const beforeRange = dataRangeText(beforeData);
    const afterRange = dataRangeText(patch.data);
    if (beforeRange !== afterRange) {
      lines.push({ label: t("Range"), before: beforeRange, after: afterRange });
    }
    const beforeAdj = beforeData?.adjustment ?? "split_dividend";
    const afterAdj = patch.data.adjustment ?? "split_dividend";
    if (beforeAdj !== afterAdj) {
      lines.push({
        label: t("Prices"),
        before: Object.hasOwn(PRICE_ADJ_LABELS, beforeAdj) ? PRICE_ADJ_LABELS[beforeAdj] : beforeAdj,
        after: Object.hasOwn(PRICE_ADJ_LABELS, afterAdj) ? PRICE_ADJ_LABELS[afterAdj] : afterAdj,
      });
    }
  }
  if (patch.params) {
    const beforeParams = (base?.settings.params ?? {}) as Record<string, unknown>;
    for (const [key, value] of Object.entries(patch.params)) {
      const prev = beforeParams[key];
      const beforeText = formatReadableValue(key, prev);
      const afterText = formatReadableValue(key, value);
      if (beforeText !== afterText) {
        lines.push({ label: labelForKey(key, paramsMeta), before: beforeText, after: afterText });
      }
    }
  }
  if (patch.run) {
    const beforeRun = flattenObject((base?.settings.run ?? {}) as Record<string, unknown>);
    const afterRun = flattenObject(patch.run);
    for (const [key, value] of Object.entries(afterRun)) {
      const beforeText = formatReadableValue(key, beforeRun[key]);
      const afterText = formatReadableValue(key, value);
      if (beforeText !== afterText) {
        lines.push({ label: labelForKey(key, paramsMeta), before: beforeText, after: afterText });
      }
    }
  }
  if (patch.libraryInputs) {
    const beforeLib = base?.libraryInputs ?? {};
    for (const [key, value] of Object.entries(patch.libraryInputs)) {
      if ((beforeLib[key] ?? null) !== (value ?? null)) {
        lines.push({
          label: `${t("Library inputs")} · ${key}`,
          before: beforeLib[key] ? t("Attached") : t("None"),
          after: value ? t("Attached") : t("Removed"),
        });
      }
    }
  }
  return lines;
}

export function DraftError({draft, message, reset, fail}: {
  draft: Draft; message: string; reset(): void; fail(reason: unknown): void;
}) {
  const [open, setOpen] = useState(false);
  const changes = draft.snapshot;
  const kind = draft.failureKind;
  const lines = pendingDraftLines(draft.baseline, changes);
  const sections = [
    changes?.mode !== undefined && t("Mode"),
    changes?.formula !== undefined && t("Formula"),
    changes?.universeCode !== undefined && t("Rule in the code"),
    changes?.data && t("Data settings"),
    changes?.params && t("Parameters"),
    changes?.run && t("Run settings"),
    changes?.libraryInputs && t("Library inputs"),
  ].filter(Boolean);

  const headline = !draft.failed
    ? message
    : kind === "conflict"
      ? t("Version conflict — another edit changed this research. {message}", { message })
      : kind === "validation"
        ? t("Could not save invalid settings: {message}", { message })
        : t("Save failed: {message}", { message });

  return <div className="qx-page-error" role="alert">
    <span>{headline}</span>
    {draft.failed ? <>
      {kind === "write" && (
        <TxButton size="sm" onClick={() => void draft.retry().then(reset, fail)}>{t("Retry save")}</TxButton>
      )}
      <TxButton size="sm" variant={kind === "conflict" ? "default" : "quiet"} onClick={() => setOpen(true)}>
        {kind === "conflict" ? t("Review differences") : t("Review draft")}
      </TxButton>
      {kind === "validation" && (
        <TxButton size="sm" variant="quiet" onClick={reset}>{t("Dismiss")}</TxButton>
      )}
      <TxDialog
        open={open}
        onOpenChange={setOpen}
        title={kind === "conflict" ? t("Version conflict") : t("Unsaved changes")}
        footer={<>
          <TxButton onClick={() => setOpen(false)}>{t("Keep editing")}</TxButton>
          <TxButton variant="primary" onClick={() => void draft.reload().then(() => { setOpen(false); reset(); }, fail)}>
            {t("Discard draft and reload")}
          </TxButton>
        </>}
      >
        {lines.length > 0 ? (
          <div className="fx-rtable">
            <table className="fx-g">
              <thead>
                <tr>
                  <th className="l">{t("Setting")}</th>
                  <th className="l">{t("Saved")}</th>
                  <th className="l">{t("Draft")}</th>
                </tr>
              </thead>
              <tbody>
                {lines.map((row, index) => (
                  <tr key={`${row.label}-${index}`}>
                    <td className="l">{row.label}</td>
                    <td className="l fx-t3">{row.before}</td>
                    <td className="l">{row.after}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : sections.length > 0 ? (
          <p>{sections.join(" · ")}</p>
        ) : null}
        <p className="fx-t2">
          {kind === "conflict"
            ? t("This research changed elsewhere. Keep editing to copy your adjustments, or discard your draft and reload the latest saved version.")
            : t("Keep editing to review or correct your changes. Reloading will discard these edits.")}
        </p>
      </TxDialog>
    </> : <TxButton size="sm" variant="quiet" onClick={reset}>{t("Dismiss")}</TxButton>}
  </div>;
}
