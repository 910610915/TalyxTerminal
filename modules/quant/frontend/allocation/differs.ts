/* Parameter diff helper comparing current Allocation draft params against a run's saved params. */
import { DEFAULTS, type MethodCapability } from "./api";
import { DELETED_ALLOCATION_FIELDS, isFieldVisible, isMaxTurnoverDisabled, type AllocationPoolEligibility } from "./settingsRules";

/** Runtime-derived keys attached during run execution (never directly edited in Allocation Setup). */
const RUNTIME_DERIVED_KEYS = new Set([
  "benchmarkColumns",
  "benchmarkLabel",
  "fxColumns", "benchmarkUnavailable", "annualization", "covAnnual",
]);

const ALLOCATION_PARAM_DEFAULTS: Record<string, unknown> = DEFAULTS;

function canonical(value: unknown): unknown {
  if (value === undefined || value === null) return "";
  if (typeof value === "number") return Number.isFinite(value) ? value : "";
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (trimmed === "") return "";
    const num = Number(trimmed);
    if (Number.isFinite(num) && String(num) === trimmed) return num;
    return trimmed;
  }
  if (Array.isArray(value)) return value.map(canonical);
  if (typeof value === "object") {
    const rec = value as Record<string, unknown>;
    return Object.fromEntries(Object.keys(rec).sort().map(k => [k, canonical(rec[k])]));
  }
  return value;
}

function canonicalPool(value: unknown): unknown {
  if (!Array.isArray(value)) return [];
  return value
    .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
    .map(row => ({
      ticker: String(row.versionId ?? row.strategyObjectId ?? row.ticker ?? "").trim(),
      group: String(row.group ?? "Other").trim(),
      versionId: String(row.versionId ?? "").trim(),
      strategyObjectId: String(row.strategyObjectId ?? "").trim(),
      from: String(row.from ?? "").trim(),
    })).sort((a,b) => a.ticker.localeCompare(b.ticker));
}

function canonicalCosts(value: unknown): unknown {
  if (!Array.isArray(value)) return [];
  return value
    .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
    .map(row => ({
      group: String(row.group ?? "Other").trim(),
      bps: Number(row.bps ?? 0),
    }))
    .sort((a, b) => a.group.localeCompare(b.group));
}

function canonicalForKey(key: string, value: unknown, params: Record<string, unknown>): unknown {
  let effective = value;
  if (effective === undefined) {
    if (key === "borrow_pct") {
      effective = Number(params.short_cap ?? 0) > 0 ? DEFAULTS.borrow_pct : 0;
    } else if (key === "margin_interest_pct") {
      const longCap = params.long_cap === "" || params.long_cap == null ? Number(DEFAULTS.long_cap) : Number(params.long_cap);
      const netVal = params.net === "" || params.net == null ? Number(DEFAULTS.net) : Number(params.net);
      effective = (Number.isFinite(longCap) && longCap > 100) || (Number.isFinite(netVal) && netVal > 100)
        ? DEFAULTS.margin_interest_pct
        : 0;
    } else {
      effective = ALLOCATION_PARAM_DEFAULTS[key];
    }
  }
  if (key === "pool") return canonicalPool(effective);
  if (key === "costs") return canonicalCosts(effective);
  return canonical(effective);
}

export function differsFrom(
  current: Record<string, unknown>,
  base: Record<string, unknown> | null | undefined,
  matrix?: Record<string, MethodCapability>,
  poolEligibility?: AllocationPoolEligibility,
): Set<string> {
  const out = new Set<string>();
  if (!base) return out;
  const keys = new Set([...Object.keys(current), ...Object.keys(base)]);
  const activeKey = (key: string, params: Record<string, unknown>) =>
    !matrix || (isFieldVisible(key, params, matrix, poolEligibility) && !(key === "max_turnover" && isMaxTurnoverDisabled(params, matrix)));
  for (const key of keys) {
    if (key.startsWith("__") || DELETED_ALLOCATION_FIELDS.has(key) || RUNTIME_DERIVED_KEYS.has(key)) continue;
    if (matrix && !activeKey(key, current) && !activeKey(key, base)) continue;
    if (JSON.stringify(canonicalForKey(key, current[key], current)) !== JSON.stringify(canonicalForKey(key, base[key], base))) {
      out.add(key);
    }
  }
  return out;
}
