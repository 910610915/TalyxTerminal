/* Pure label registries, pool/cost builders, and client-side validation helpers for Allocation Settings. */
import { t } from "../../i18n";
import { symbolEntryDisplay, symbolEntryId, type DataSettings, type Instrument } from "../../objects";
import { mdy } from "../../shared/format";
import { DEFAULTS } from "../api";
import type {
  BudgetRow,
  CostRow,
  GroupLimitRow,
  MethodCapability,
  PoolRow,
  StrategyLibraryCandidate,
  WorkspaceStrategyCandidate,
} from "../api";
import { readAxis } from "../axis";
import { capabilityOf, isMaxTurnoverDisabled, type AllocationPoolEligibility } from "../settingsRules";

export const OBJECTIVE_LABELS: Record<string, string> = {
  equal_weight: t("Equal weight"),
  inverse_volatility: t("Inverse volatility"),
  min_risk: t("Minimum risk"),
  max_ratio: t("Maximum ratio"),
  risk_parity: t("Risk parity"),
  hrp: t("Hierarchical risk parity"),
  benchmark_tracking: t("Benchmark tracking"),
  max_utility: t("Maximum utility"),
  max_return: t("Maximum return"),
  risk_budget: t("Risk budget by group"),
  max_diversification: t("Maximum diversification"),
  herc: t("Hierarchical equal risk contribution"),
  nco: t("Nested clusters"),
  schur: t("Schur complementary"),
};

export const RISK_MEASURE_LABELS: Record<string, string> = {
  variance: t("Variance"),
  standard_deviation: t("Standard deviation"),
  cvar: t("CVaR"),
  max_drawdown: t("Max drawdown"),
  cdar: t("CDaR"),
  semi_deviation: t("Semi deviation"),
  semi_variance: t("Semi variance"),
  mean_absolute_deviation: t("Mean absolute deviation"),
  evar: t("EVaR"),
  worst_realization: t("Worst realization"),
  average_drawdown: t("Average drawdown"),
  edar: t("EDaR"),
  first_lower_partial_moment: t("First lower partial moment"),
  ulcer_index: t("Ulcer index"),
  gini_mean_difference: t("Gini mean difference"),
};

export const COVARIANCE_LABELS: Record<string, string> = {
  ledoit_wolf: t("Ledoit-Wolf"),
  empirical: t("Sample"),
  ew: t("Exponentially weighted"),
  denoise: t("Denoised"),
  oas: t("Oracle approximating shrinkage"),
  shrunk: t("Shrunk"),
  gerber: t("Gerber"),
  detone: t("Detoned"),
  graphical_lasso: t("Graphical lasso"),
  geodesic: t("Geodesic shrinkage"),
};

export const FREQUENCY_LABELS: Record<string, string> = {
  daily: t("Daily"),
  weekly: t("Weekly"),
  monthly: t("Monthly"),
  quarterly: t("Quarterly"),
  yearly: t("Yearly"),
};

export const shownDay = (value: string | undefined) =>
  /^\d{4}-\d{2}-\d{2}$/.test(value ?? "") ? mdy(new Date(`${value}T00:00:00Z`)) : (value ?? "");

export function listValues(text: string) {
  return readAxis("lookback", text).values.map(Number);
}

export function defaultGroupBps(group: string): number {
  return (DEFAULTS.costs.find(r => r.group === group) ?? DEFAULTS.costs.find(r => r.group === "Other")!).bps;
}

export function defaultGroupForInstrument(inst: Instrument): string {
  const map: Record<string, string> = {
    equity: "Stocks",
    fund: "Funds",
    crypto: "Crypto",
    commodity: "Commodities",
    fx: "Currencies",
    index: "Indices",
  };
  return map[inst.assetClass ?? ""] ?? "Other";
}

const PERP_SETTLE_SUFFIXES = [":USDT", ":USD", ":USDC", ":BUSD", ":BTC", ":ETH"];
const PERP_MARKERS = ["-SWAP", "_SWAP", "-PERP", "_PERP", ".PERP", "_SWAP_"];

export function isPerpetualPoolRow(row: PoolRow): boolean {
  if (row.versionId || row.strategyObjectId || row.kind === "strategy_returns" || row.kind === "workspace_strategy") {
    return false;
  }
  const mt = String(row.marketType ?? "").trim().toLowerCase();
  if (mt) return mt === "swap" || mt === "perpetual" || mt === "perp";
  const ac = String(row.assetClass ?? "").trim().toLowerCase();
  if (ac === "crypto_perp") return true;
  const upper = String(row.ticker || row.instrumentId || "").trim().toUpperCase();
  if (!upper) return false;
  const colon = upper.indexOf(":");
  const body = colon > 0 && !upper.slice(0, colon).includes("/") ? upper.slice(colon + 1) : upper;
  if (body.includes("/") && PERP_SETTLE_SUFFIXES.some(sfx => body.endsWith(sfx))) return true;
  if (PERP_MARKERS.some(marker => body.includes(marker))) return true;
  return (body.endsWith("SWAP") || body.endsWith("PERP")) && /[-_:]/.test(body);
}

export function poolHasPerpetual(pool: PoolRow[]): boolean {
  return pool.some(isPerpetualPoolRow);
}

/** Matches native `borrow_eligible_mask`: True for regular equities/ETFs/spot, False for perpetuals and strategy streams. */
export function isBorrowEligiblePoolRow(row: PoolRow): boolean {
  if (
    row.versionId
    || row.strategyObjectId
    || row.kind === "strategy_returns"
    || row.kind === "workspace_strategy"
    || (row.group || "") === "Strategies"
  ) {
    return false;
  }
  return !isPerpetualPoolRow(row);
}

export function poolHasBorrowEligible(pool: PoolRow[]): boolean {
  return pool.some(isBorrowEligiblePoolRow);
}

/** Single-source-of-truth pool eligibility combining explicit pool rows with backend-resolved dynamic universes. */
export function computeAllocationPoolEligibility(
  pool: PoolRow[],
  opts?: {
    hasDynamicUniverse?: boolean;
    universeResolved?: boolean;
    resolvedHasPerp?: boolean;
    resolvedHasBorrowEligible?: boolean;
  },
): { hasPerp: boolean; unresolvedDynamic: boolean; showFundingToggle: boolean; hasBorrowEligible: boolean; poolEligibility: AllocationPoolEligibility } {
  const hasDynamic = Boolean(opts?.hasDynamicUniverse);
  const resolved = Boolean(opts?.universeResolved);
  const unresolvedDynamic = hasDynamic && !resolved;
  const hasPerp = poolHasPerpetual(pool) || Boolean(resolved && opts?.resolvedHasPerp);
  const showFundingToggle = hasPerp || unresolvedDynamic;
  let hasBorrowEligible: boolean;
  if (poolHasBorrowEligible(pool)) {
    hasBorrowEligible = true;
  } else if (resolved && opts?.resolvedHasBorrowEligible !== undefined) {
    hasBorrowEligible = opts.resolvedHasBorrowEligible;
  } else if (hasDynamic) {
    hasBorrowEligible = true;
  } else {
    hasBorrowEligible = pool.length === 0;
  }
  return {
    hasPerp,
    unresolvedDynamic,
    showFundingToggle,
    hasBorrowEligible,
    poolEligibility: { hasBorrowEligible, hasPerp: showFundingToggle },
  };
}

/** Merge Market symbols from data.symbols and strategy entries (snapshots & workspace strategies) from params.pool into unified PoolRow[]. */
export function buildPoolRows(data: DataSettings, rawPool: unknown): PoolRow[] {
  const saved = Array.isArray(rawPool) ? (rawPool as PoolRow[]) : [];
  const byTicker = new Map(saved.filter(r => !r.versionId && !r.strategyObjectId).map(r => [r.instrumentId || r.ticker, r]));
  const rows: PoolRow[] = [];

  for (const sym of data.symbols ?? []) {
    const id = symbolEntryId(sym);
    const ticker = symbolEntryDisplay(sym);
    const existing = byTicker.get(id) ?? byTicker.get(ticker);
    const inst = typeof sym === "string" ? undefined : sym.instrument;
    const marketType = inst?.marketType ?? existing?.marketType;
    const assetClass = inst?.assetClass ?? existing?.assetClass;
    rows.push({
      ticker,
      name: inst?.name ?? ticker,
      instrumentId: id,
      group: existing?.group || (inst ? defaultGroupForInstrument(inst) : "Other"),
      currency: existing?.currency || inst?.currency || inst?.quote || "",
      from: existing?.from ?? "",
      ...(marketType ? { marketType } : {}),
      ...(assetClass ? { assetClass } : {}),
    });
  }

  for (const item of saved) {
    if (!item.versionId && !item.strategyObjectId && !rows.some(r => (item.instrumentId ? item.instrumentId === r.instrumentId : r.ticker === item.ticker))) {
      rows.push(item);
    }
    if (item.versionId) {
      rows.push({
        ticker: item.ticker || item.name || item.versionId,
        name: item.name || item.ticker || item.versionId,
        group: item.group || "Strategies",
        currency: item.currency,
        from: item.from ?? "",
        kind: "strategy_returns",
        versionId: item.versionId,
        version: item.version,
        calendarId: item.calendarId,
        netOfCost: item.netOfCost,
      });
    } else if (item.strategyObjectId) {
      rows.push({
        ticker: item.ticker || item.name || item.strategyObjectId,
        name: item.name || item.ticker || item.strategyObjectId,
        group: item.group || "Strategies",
        currency: item.currency,
        from: item.from ?? "",
        kind: "workspace_strategy",
        strategyObjectId: item.strategyObjectId,
        resolvedRunId: item.resolvedRunId ?? null,
        resolvedRunNumber: item.resolvedRunNumber ?? null,
      });
    }
  }
  return rows;
}

/** Add an immutable strategy_returns snapshot version to pool rows (deduplicated by versionId). */
export function withStrategySnapshot(rows: PoolRow[], snap: StrategyLibraryCandidate): PoolRow[] {
  if (rows.some(r => r.versionId === snap.versionId)) return rows;
  return [
    ...rows,
    {
      ticker: snap.name,
      name: snap.name,
      group: "Strategies",
      currency: snap.currency,
      from: "",
      kind: "strategy_returns",
      versionId: snap.versionId,
      version: snap.version,
      calendarId: snap.calendarId,
      netOfCost: snap.netOfCost,
    },
  ];
}

/** Add a workspace strategy reference to pool rows (deduplicated by strategyObjectId). */
export function withWorkspaceStrategy(rows: PoolRow[], strategy: WorkspaceStrategyCandidate): PoolRow[] {
  if (rows.some(r => r.strategyObjectId === strategy.objectId)) return rows;
  return [
    ...rows,
    {
      ticker: strategy.name,
      name: strategy.name,
      group: "Strategies",
      currency: strategy.currency ?? "",
      from: "",
      kind: "workspace_strategy",
      strategyObjectId: strategy.objectId,
      resolvedRunId: strategy.runId,
      resolvedRunNumber: strategy.runNumber,
    },
  ];
}

/** Ensure per-group fee rates cover every group in the pool (Strategies defaults to 0 bps). */
export function normalizeGroupCosts(pool: PoolRow[], rawCosts: unknown): CostRow[] {
  const existing = new Map(
    (Array.isArray(rawCosts) ? (rawCosts as CostRow[]) : []).map(r => [r.group, Number(r.bps ?? 0)]),
  );
  const groups = Array.from(new Set(pool.map(r => r.group || "Other")));
  return groups.map(group => ({
    group,
    bps: existing.has(group) ? existing.get(group)! : defaultGroupBps(group),
  }));
}

/** Client-side format validation for custom allocation benchmark text ("SPY 60%, IEF 40%" or "QQQ"). */
export function benchmarkSyntaxError(text: string): string | null {
  const raw = text.trim();
  if (!raw) return null;
  const pieces = raw.split(",").map(part => part.trim());
  if (pieces.some(part => part === "")) return t("Finish the benchmark entry after the comma");
  let total = 0;
  for (const piece of pieces) {
    const words = piece.split(/\s+/);
    if (words.length > 2) return t("Write each entry as SYMBOL or SYMBOL 60%");
    if (words.length === 1) {
      if (pieces.length > 1) return t("Give each symbol a percent weight adding up to 100%");
      total += 100;
    } else {
      if (!words[1].endsWith("%")) return t("Write weights as percentages, e.g. SPY 60%, IEF 40%");
      const weight = Number(words[1].slice(0, -1));
      if (!Number.isFinite(weight) || weight <= 0) return t("Each weight must be a positive percent");
      total += weight;
    }
  }
  if (Math.abs(total - 100) > 1e-3) return t("Weights add up to {total}%, must be 100%", { total: Number(total.toFixed(2)) });
  return null;
}

export interface AllocationFieldErrors {
  min_weight?: string;
  max_weight?: string;
  min_return?: string;
  borrow_pct?: string;
  margin_interest_pct?: string;
  net?: string;
  max_turnover?: string;
  max_tracking?: string;
  risk_cap?: string;
  budget: Record<string, string>;
  budgetTotal?: string;
  group_limits: Record<string, { min?: string; max?: string }>;
  first: string | null;
}

export function parseOptionalNumber(raw: unknown): { empty: true } | { empty: false; ok: false } | { empty: false; ok: true; value: number } {
  const text = raw === null || raw === undefined ? "" : String(raw).trim();
  if (text === "") return { empty: true };
  if (text === "-" || text === "." || text === "-.") return { empty: false, ok: false };
  const value = Number(text);
  return Number.isFinite(value) ? { empty: false, ok: true, value } : { empty: false, ok: false };
}

/** Client-side field validation matching `allocation_limits.py` bounds for all raw numeric inputs. */
export function allocationFieldErrors(
  values: Record<string, unknown>,
  capabilities: Record<string, MethodCapability>,
  groups: string[],
  poolEligibility?: AllocationPoolEligibility,
): AllocationFieldErrors {
  const objective = String(values.objective ?? DEFAULTS.objective);
  const caps = capabilityOf(objective, capabilities);
  const turnoverDisabled = isMaxTurnoverDisabled(values, capabilities);
  const errors: AllocationFieldErrors = { budget: {}, group_limits: {}, first: null };
  const recordFirst = (msg: string | undefined) => {
    if (msg && !errors.first) errors.first = msg;
  };

  if (caps.assetBounds) {
    const minP = parseOptionalNumber(values.min_weight);
    const maxP = parseOptionalNumber(values.max_weight);
    if (!minP.empty && !minP.ok) {
      errors.min_weight = t("Enter a valid percentage");
    } else if (!minP.empty && minP.ok && minP.value < 0 && !caps.short) {
      errors.min_weight = t("Must be at least 0% (this method does not support short positions)");
    }
    if (!maxP.empty && !maxP.ok) {
      errors.max_weight = t("Enter a valid percentage");
    }
    if (!minP.empty && minP.ok && !maxP.empty && maxP.ok && minP.value > maxP.value) {
      if (!errors.min_weight) errors.min_weight = t("Must be at most {max}%", { max: maxP.value });
      if (!errors.max_weight) errors.max_weight = t("Must be at least {min}%", { min: minP.value });
    }
    recordFirst(errors.min_weight);
    recordFirst(errors.max_weight);
  }

  if (caps.budget && groups.length > 0) {
    const savedBudget = Array.isArray(values.budget) ? (values.budget as BudgetRow[]) : [];
    let sum = 0;
    let hasInvalidRow = false;
    for (const group of groups) {
      const found = savedBudget.find(r => r.group === group);
      const rawShare = found ? found.share : 100 / groups.length;
      const parsed = parseOptionalNumber(rawShare);
      if (parsed.empty || !parsed.ok || parsed.value < 0) {
        errors.budget[group] = t("Must be 0% or more");
        hasInvalidRow = true;
        recordFirst(errors.budget[group]);
      } else {
        sum += parsed.value;
      }
    }
    if (hasInvalidRow || !Number.isFinite(sum)) {
      errors.budgetTotal = t("Enter a non-negative percentage for each group (must sum to 100%)");
      recordFirst(errors.budgetTotal);
    } else if (Math.abs(sum - 100) > 1e-6) {
      errors.budgetTotal = t("Risk budget shares sum to {sum}%, must be 100%", { sum: Number(sum.toFixed(2)) });
      recordFirst(errors.budgetTotal);
    }
  }

  if (caps.minReturn) {
    const parsed = parseOptionalNumber(values.min_return);
    if (!parsed.empty && !parsed.ok) {
      errors.min_return = t("Enter a valid percentage");
      recordFirst(errors.min_return);
    }
  }

  if (caps.groupBounds && groups.length > 0) {
    const savedLimits = Array.isArray(values.group_limits) ? (values.group_limits as GroupLimitRow[]) : [];
    for (const group of groups) {
      const found = savedLimits.find(r => r.group === group);
      const minP = parseOptionalNumber(found?.min ?? "");
      const maxP = parseOptionalNumber(found?.max ?? "");
      const rowErr: { min?: string; max?: string } = {};
      if (!minP.empty && !minP.ok) rowErr.min = t("Enter a valid percentage");
      if (!maxP.empty && !maxP.ok) rowErr.max = t("Enter a valid percentage");
      if (!minP.empty && minP.ok && !maxP.empty && maxP.ok && minP.value > maxP.value) {
        if (!rowErr.min) rowErr.min = t("Must be at most {max}%", { max: maxP.value });
        if (!rowErr.max) rowErr.max = t("Must be at least {min}%", { min: minP.value });
      }
      if (rowErr.min || rowErr.max) {
        errors.group_limits[group] = rowErr;
        recordFirst(rowErr.min ?? rowErr.max);
      }
    }
  }

  if (caps.maxTurnover && !turnoverDisabled) {
    const parsed = parseOptionalNumber(values.max_turnover);
    if (!parsed.empty && (!parsed.ok || parsed.value < 0)) {
      errors.max_turnover = t("Must be 0% or more");
      recordFirst(errors.max_turnover);
    }
  }

  if (caps.tracking) {
    const parsed = parseOptionalNumber(values.max_tracking);
    if (!parsed.empty && (!parsed.ok || parsed.value <= 0)) {
      errors.max_tracking = t("Must be above 0%");
      recordFirst(errors.max_tracking);
    }
  }

  if (caps.riskCaps.length > 0) {
    const parsed = parseOptionalNumber(values.risk_cap);
    if (!parsed.empty && (!parsed.ok || parsed.value <= 0)) {
      errors.risk_cap = t("Must be above 0%");
      recordFirst(errors.risk_cap);
    }
  }

  {
    const parsed = parseOptionalNumber(values.net);
    if (!parsed.empty) {
      if (!parsed.ok) {
        errors.net = t("Enter a valid percentage");
      } else if (!caps.net && (parsed.value < 0 || parsed.value > 100)) {
        errors.net = t("Must be between 0% and 100%");
      }
      recordFirst(errors.net);
    }
  }

  if (caps.short && Number(values.short_cap ?? 0) > 0 && (poolEligibility?.hasBorrowEligible ?? true)) {
    const parsed = parseOptionalNumber(values.borrow_pct);
    if (!parsed.empty && (!parsed.ok || parsed.value < 0 || parsed.value > 100)) {
      errors.borrow_pct = t("Must be between 0% and 100%");
      recordFirst(errors.borrow_pct);
    }
  }

  const longCapNum = values.long_cap === "" || values.long_cap == null ? Number(DEFAULTS.long_cap) : Number(values.long_cap);
  const netNum = values.net === "" || values.net == null ? Number(DEFAULTS.net) : Number(values.net);
  if (
    (caps.short || caps.net)
    && ((Number.isFinite(longCapNum) && longCapNum > 100) || (Number.isFinite(netNum) && netNum > 100))
    && (poolEligibility?.hasBorrowEligible ?? true)
  ) {
    const parsed = parseOptionalNumber(values.margin_interest_pct);
    if (!parsed.empty && (!parsed.ok || parsed.value < 0 || parsed.value > 100)) {
      errors.margin_interest_pct = t("Must be between 0% and 100%");
      recordFirst(errors.margin_interest_pct);
    }
  }

  return errors;
}

export function poolImpact(before: PoolRow[], after: PoolRow[], values: Record<string, unknown>) {
  const current = new Set(after.map(row => row.group));
  const old = new Set(before.map(row => row.group));
  const removed = [...old].filter(group => !current.has(group));
  const limits = (values.group_limits as GroupLimitRow[] | undefined) ?? [];
  const budget = (values.budget as BudgetRow[] | undefined) ?? [];
  const changedBudget = budget.length > 0 && (!!removed.length || [...current].some(group => !old.has(group)));
  return { removed, changedBudget, limits: limits.filter(row => !removed.includes(row.group)) };
}
