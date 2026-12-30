/* Exact 14-method Allocation capability visibility & disabled rules (mirrors native/allocation_capabilities.json).
   Zero legacy fields: cardinality, threshold, robust_returns, robust_covariance, cost_multiple, linear are removed. */
import { DEFAULT_CAPABILITIES, DEFAULTS, type MethodCapability } from "./api";
import { t } from "../i18n";

const ADVANCED_OBJECTIVE_NAMES: Record<string, () => string> = {
  max_utility: () => t("Maximum utility"),
  max_return: () => t("Maximum return"),
  risk_budget: () => t("Risk budget by group"),
  max_diversification: () => t("Maximum diversification"),
  herc: () => t("Hierarchical equal risk contribution"),
  nco: () => t("Nested clusters"),
  schur: () => t("Schur complementary"),
};

const objectives = Object.keys(DEFAULT_CAPABILITIES);
export const PRIMARY_OBJECTIVES = objectives.filter(name => DEFAULT_CAPABILITIES[name].tier === "primary");
export const ADVANCED_OBJECTIVES = objectives.filter(name => DEFAULT_CAPABILITIES[name].tier === "advanced");

export const PRIMARY_RISK_MEASURES = [
  "variance",
  "standard_deviation",
  "cvar",
  "max_drawdown",
  "cdar",
] as const;

export const PRIMARY_COVARIANCES = [
  "ledoit_wolf",
  "empirical",
  "ew",
  "denoise",
] as const;

/** All 15 legacy deleted fields — always hidden & stripped from UI payloads. */
export const DELETED_ALLOCATION_FIELDS = new Set([
  "cardinality",
  "threshold",
  "linear",
  "objective_parameters",
  "covariance_parameters",
  "robust_returns",
  "robust_covariance",
  "cost_multiple",
  "shocks",
  "heldOut",
  "heldOutFrom",
]);

export function capabilityOf(
  objective: string,
  matrix: Record<string, MethodCapability> = DEFAULT_CAPABILITIES,
): MethodCapability {
  return matrix[objective];
}

export interface AllocationPoolEligibility {
  hasBorrowEligible?: boolean;
  hasPerp?: boolean;
}

/** Whether a field is visible for the active objective + values under the 14-method capability matrix. */
export function isFieldVisible(
  field: string,
  values: Record<string, unknown>,
  matrix: Record<string, MethodCapability> = DEFAULT_CAPABILITIES,
  poolEligibility?: AllocationPoolEligibility,
): boolean {
  if (DELETED_ALLOCATION_FIELDS.has(field)) return false;
  const objective = String(values.objective ?? "min_risk");
  const caps = capabilityOf(objective, matrix);
  switch (field) {
    case "min_weight":
    case "max_weight": return caps.assetBounds;
    case "group_limits": return caps.groupBounds;
    case "covariance": return caps.covariance;
    case "budget": return caps.budget;
    case "risk_aversion": return caps.riskAversion;
    case "ew_half_life": return caps.covariance && String(values.covariance ?? "ledoit_wolf") === "ew";
    case "min_return": return caps.minReturn;
    case "expected_returns": return caps.returns;
    case "confidence": return caps.confidence;
    case "l1":
    case "l2": return caps.regularization;
    case "long_cap":
    case "short_cap": return caps.short;
    case "borrow_pct": return caps.short && Number(values.short_cap ?? 0) > 0 && (poolEligibility?.hasBorrowEligible ?? true);
    case "margin_interest_pct": {
      if (!caps.short && !caps.net) return false;
      const longCap = values.long_cap === "" || values.long_cap == null ? Number(DEFAULTS.long_cap) : Number(values.long_cap);
      const netVal = values.net === "" || values.net == null ? Number(DEFAULTS.net) : Number(values.net);
      return ((Number.isFinite(longCap) && longCap > 100) || (Number.isFinite(netVal) && netVal > 100))
        && (poolEligibility?.hasBorrowEligible ?? true);
    }
    case "include_funding": return poolEligibility?.hasPerp ?? true;
    case "net": return true;
    case "max_turnover": return caps.maxTurnover;
    case "max_tracking": return caps.tracking;
    case "risk_cap":
    case "risk_cap_measure": return caps.riskCaps.length > 0;
    case "cost_aware": return caps.costAware;
    case "distance":
    case "linkage": return caps.tree;
    case "risk_measure": return caps.measure;
    case "risk_free_pct": return String(values.risk_free ?? DEFAULTS.risk_free) === "fixed";
    default: return true;
  }
}

/** For the 4 homogeneous methods (max_ratio, risk_parity, risk_budget, max_diversification),
    portfolio total turnover cap is disabled when net exposure == 0% (market-neutral budget == 0). */
export function isMaxTurnoverDisabled(
  values: Record<string, unknown>,
  matrix: Record<string, MethodCapability> = DEFAULT_CAPABILITIES,
): boolean {
  const objective = String(values.objective ?? "min_risk");
  const caps = capabilityOf(objective, matrix);
  if (!caps.maxTurnover) return true;
  if (!caps.maxTurnoverRequiresNonZeroNet) return false;
  const net = values.net === "" || values.net == null ? 100 : Number(values.net);
  return Number.isFinite(net) && Math.abs(net) < 1e-9;
}

/** Build a clean concise summary of non-default Advanced settings for the collapsible Advanced header. */
export function advancedSummary(
  values: Record<string, unknown>,
  matrix: Record<string, MethodCapability> = DEFAULT_CAPABILITIES,
  poolEligibility?: AllocationPoolEligibility,
): string {
  const parts: string[] = [];
  const obj = String(values.objective ?? "min_risk");
  const caps = capabilityOf(obj, matrix);
  if (caps.tier === "advanced") parts.push(ADVANCED_OBJECTIVE_NAMES[obj]?.() ?? obj.replace(/_/g, " "));
  if (caps.riskAversion && values.risk_aversion != null && Number(values.risk_aversion) !== 1) {
    parts.push(`λ=${values.risk_aversion}`);
  }
  if (String(values.covariance ?? "ledoit_wolf") === "ew") {
    parts.push(`hl=${values.ew_half_life ?? 40}d`);
  }
  if (caps.minReturn && values.min_return !== "" && values.min_return != null) {
    parts.push(`min≥${values.min_return}%`);
  }
  if (caps.maxTurnover && !isMaxTurnoverDisabled(values, matrix) && values.max_turnover !== "" && values.max_turnover != null) {
    parts.push(`to≤${values.max_turnover}%`);
  }
  if (caps.costAware && Boolean(values.cost_aware)) parts.push(t("cost-aware"));
  const netPct = values.net === "" || values.net == null ? 100 : Number(values.net);
  if ((caps.short && Number(values.short_cap ?? 0) > 0) || (Number.isFinite(netPct) && netPct !== 100)) {
    parts.push(t("net {pct}%", { pct: Number.isFinite(netPct) ? netPct : 100 }));
  }
  if (
    caps.short
    && Number(values.short_cap ?? 0) > 0
    && (poolEligibility?.hasBorrowEligible ?? true)
    && values.borrow_pct != null
    && Number(values.borrow_pct) !== DEFAULTS.borrow_pct
  ) {
    parts.push(t("borrow {pct}%", { pct: Number(values.borrow_pct) }));
  }
  const longCapPct = values.long_cap === "" || values.long_cap == null ? Number(DEFAULTS.long_cap) : Number(values.long_cap);
  if (
    (caps.short || caps.net)
    && ((Number.isFinite(longCapPct) && longCapPct > 100) || (Number.isFinite(netPct) && netPct > 100))
    && (poolEligibility?.hasBorrowEligible ?? true)
    && values.margin_interest_pct != null
    && Number(values.margin_interest_pct) !== DEFAULTS.margin_interest_pct
  ) {
    parts.push(t("margin {pct}%", { pct: Number(values.margin_interest_pct) }));
  }
  const gl = Array.isArray(values.group_limits)
    ? (values.group_limits as { min?: string; max?: string }[]).filter(r => (r.min ?? "") !== "" || (r.max ?? "") !== "")
    : [];
  if (gl.length) parts.push(t("{count} group limits", { count: gl.length }));
  const align = String(values.align ?? "auto");
  if (align !== "auto") {
    parts.push(
      align === "common" || align === "daily" ? t("Daily")
        : align === "weekly" ? t("Weekly (W-FRI)")
        : align === "monthly" ? t("Monthly") : align,
    );
  }
  return parts.join(" · ");
}

/** Clean params payload before sending to backend update_object (strips legacy/inapplicable keys cleanly). */
export function sanitizeAllocationParams(
  values: Record<string, unknown>,
  matrix: Record<string, MethodCapability> = DEFAULT_CAPABILITIES,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(values)) {
    if (k.startsWith("__") || DELETED_ALLOCATION_FIELDS.has(k)) continue;
    if (!isFieldVisible(k, values, matrix)) continue;
    if (k === "max_turnover" && isMaxTurnoverDisabled(values, matrix)) continue;
    if (k === "group_limits" && Array.isArray(v)) {
      out[k] = (v as Record<string, unknown>[]).map(row => ({
        group: String(row.group ?? ""),
        min: String(row.min ?? ""),
        max: String(row.max ?? ""),
      }));
      continue;
    }
    if (k === "pool" && Array.isArray(v)) {
      out[k] = (v as Record<string, unknown>[]).map(row => {
        const clean: Record<string, unknown> = {
          ticker: String(row.ticker ?? ""),
          group: String(row.group ?? "Other"),
          currency: String(row.currency ?? ""),
          from: String(row.from ?? ""),
        };
        if (row.name) clean.name = String(row.name);
        if (row.instrumentId) clean.instrumentId = row.instrumentId;
        if (row.marketType) clean.marketType = String(row.marketType);
        if (row.assetClass) clean.assetClass = String(row.assetClass);
        if (row.versionId) {
          clean.kind = "strategy_returns";
          clean.versionId = String(row.versionId);
        } else if (row.strategyObjectId) {
          clean.kind = "workspace_strategy";
          clean.strategyObjectId = String(row.strategyObjectId);
          if (row.resolvedRunId) clean.resolvedRunId = String(row.resolvedRunId);
        }
        return clean;
      });
      continue;
    }
    out[k] = v;
  }
  return out;
}

const REMOVABLE_ALLOCATION_PARAMS = [
  "max_turnover",
  "min_return",
  "confidence",
  "cost_aware",
  "short_cap",
  "borrow_pct",
  "margin_interest_pct",
  "l1",
  "l2",
  "max_tracking",
  "risk_cap",
  "budget",
  "risk_aversion",
  "ew_half_life",
  "distance",
  "linkage",
  "expected_returns",
  "risk_measure",
  ...DELETED_ALLOCATION_FIELDS,
];

/** Build a merge-safe update_object params patch: sets stripped/inapplicable keys to explicit `null` so backend `_merge_settings` deletes them. */
export function buildAllocationParamsPatch(
  next: Record<string, unknown>,
  previous: Record<string, unknown> | null | undefined,
  matrix: Record<string, MethodCapability> = DEFAULT_CAPABILITIES,
): Record<string, unknown> {
  const clean = sanitizeAllocationParams(next, matrix);
  const patch: Record<string, unknown> = { ...clean };
  const keysToCheck = new Set<string>([
    ...REMOVABLE_ALLOCATION_PARAMS,
    ...Object.keys(previous ?? {}),
    ...Object.keys(next),
  ]);
  for (const key of keysToCheck) {
    if (key.startsWith("__")) continue;
    if (!(key in clean)) {
      if (!previous || key in previous || key in next) {
        patch[key] = null;
      }
    }
  }
  return patch;
}
