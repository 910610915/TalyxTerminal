/* Market Data panel · Sources tab · Pure model helpers: category grouping, priority gating,
   coverage/gives formatting, MT5 terminal/timezone helpers, and source configuration validation. */
import type { Json } from "@talyx/sdk";
import { t } from "../i18n";
import type { SettingSpec, SourceCategoryId } from "../panel/data";
import {
  basisLabel,
  datasetKindLabel,
  liveModeLabel,
  marketLabel,
  type LiveSourceRow,
  type Mt5CachedStatus,
  type Mt5TerminalInfo,
} from "./dataPanelShared";
import type { Group } from "./QuoteTable";
import { normalizeTerminalPath } from "./sourceHealth";

export const SOURCE_CATEGORY_ORDER: readonly SourceCategoryId[] = [
  "equities",
  "fx_local",
  "paid",
  "crypto",
  "reference",
];

export const DEFAULT_COLLAPSED_CATEGORIES: ReadonlySet<SourceCategoryId> = new Set([
  "crypto",
  "reference",
]);

export function sourceCategoryLabel(cat: SourceCategoryId): string {
  switch (cat) {
    case "equities": return t("Equities & Multi-Asset");
    case "fx_local": return t("FX / Metals & Local Terminals");
    case "paid": return t("Professional & Usage-Billed");
    case "crypto": return t("Crypto Exchanges");
    case "reference": return t("Directories & Fundamentals");
  }
}

/** Declarative category fallback when a source row omits `category` (e.g. unit test fixtures). */
export function sourceCategoryOf(
  row: Pick<LiveSourceRow, "category" | "paid" | "usageBilled" | "localGateway" | "coverage">,
): SourceCategoryId {
  if (row.category && SOURCE_CATEGORY_ORDER.includes(row.category)) return row.category;
  if (row.paid || row.usageBilled) return "paid";
  if (row.localGateway) return "fx_local";
  const hasVenueCrypto = row.coverage.some(
    c => (c.scope.venues?.length ?? 0) > 0 && (
      c.kind === "bars"
      || c.kind === "liquidations"
      || c.kind === "open_interest"
      || c.kind === "funding_rate"
      || c.kind === "long_short_account_ratio"
    ),
  );
  if (hasVenueCrypto) return "crypto";
  const hasPriceKind = row.coverage.some(c => c.kind === "bars" || c.kind === "quotes" || c.kind === "trades");
  if (!hasPriceKind && row.coverage.length > 0) return "reference";
  return "equities";
}

/** Concise plan/tier note from backend source metadata shown in the Sources detail pane. */
export function sourceDetailNote(source: Pick<LiveSourceRow, "note" | "plan">): string | null {
  return source.note?.trim() || source.plan?.trim() || null;
}

/** True iff the detail panel should expose the plain-language "Usage priority" selector (Standard vs Supplement only). */
export function shouldShowUsagePriority(
  row: Pick<LiveSourceRow, "enabled" | "hasCompetingOverlap" | "usageBilled">,
): boolean {
  return Boolean(row.enabled && (row.hasCompetingOverlap || row.usageBilled));
}

/** Group sources into the 5 collapsible UX categories with enabled/total counts. */
export function groupSourcesByCategory(sources: ReadonlyArray<LiveSourceRow>): Group<LiveSourceRow>[] {
  const buckets = new Map<SourceCategoryId, LiveSourceRow[]>();
  for (const cat of SOURCE_CATEGORY_ORDER) buckets.set(cat, []);
  for (const row of sources) {
    const cat = sourceCategoryOf(row);
    buckets.get(cat)!.push(row);
  }
  const groups: Group<LiveSourceRow>[] = [];
  for (const cat of SOURCE_CATEGORY_ORDER) {
    const rows = buckets.get(cat)!;
    if (rows.length === 0) continue;
    const enabledCount = rows.filter(r => r.enabled).length;
    groups.push({
      id: cat,
      name: sourceCategoryLabel(cat),
      rows,
      note: t("{enabled} / {total}", { enabled: enabledCount, total: rows.length }),
    });
  }
  return groups;
}

const REFERENCE_COVERAGE_KINDS = new Set([
  "directory",
  "listings",
  "constituents",
  "reference",
  "members",
  "classification",
  "categories",
  "code_history",
  "index_weights",
]);

export function parseMt5TimezoneRule(effectiveRule: string): { rule: string; offset: number } {
  if (effectiveRule.startsWith("fixed:")) {
    const parsed = Number(effectiveRule.slice(6));
    return { rule: "fixed", offset: Number.isFinite(parsed) ? parsed : 0 };
  }
  return { rule: effectiveRule || "ny17", offset: 3 };
}

export function canApplyMt5Timezone(
  rule: string,
  offset: number,
  effectiveRule: string,
  needsTimezoneSelection: boolean,
): boolean {
  if (!rule) return false;
  if (needsTimezoneSelection) return true;
  const nextValue = rule === "fixed" ? `fixed:${offset}` : rule;
  return nextValue !== effectiveRule;
}

export const MT5_MANUAL_PATH_OPTION = "__manual__";

export function canApplyMt5TerminalPath(
  draftPath: string,
  currentPath: string,
  hasTerminals: boolean,
): boolean {
  const trimmed = draftPath.trim();
  if (!trimmed) return false;
  if (!hasTerminals) return true;
  return normalizeTerminalPath(trimmed) !== normalizeTerminalPath(currentPath);
}

export function mt5TerminalOptionLabel(
  term: Mt5TerminalInfo,
  allTerminals: ReadonlyArray<Mt5TerminalInfo>,
): string {
  const base = term.server || term.folder || term.label || term.path;
  const label = term.account ? `${base} (${term.account})` : base;
  const dupCount = allTerminals.filter(other => {
    const otherBase = other.server || other.folder || other.label || other.path;
    const otherLabel = other.account ? `${otherBase} (${other.account})` : otherBase;
    return otherLabel === label;
  }).length;
  return dupCount > 1 && base !== term.path ? `${label} — ${term.path}` : label;
}

export function formatSourceGivesSummary(source: Pick<LiveSourceRow, "coverage">): string {
  const markets = [
    ...new Set(source.coverage.flatMap(c => [...(c.scope.markets ?? []), ...(c.scope.venues ?? [])]).map(marketLabel)),
  ];
  if (!markets.length) return "—";
  return markets.length > 3 ? `${markets.slice(0, 3).join(", ")} +${markets.length - 3}` : markets.join(", ");
}

export function buildSourceGivesRows(
  source: Pick<LiveSourceRow, "source" | "coverage">,
): Array<{ left: string; right: string }> {
  const ownNames = new Set(
    [source.source.name, t(source.source.name)]
      .map(name => name.trim().toLowerCase())
      .filter(Boolean),
  );
  const seen = new Set<string>();
  const rows: Array<{ left: string; right: string }> = [];
  for (const c of source.coverage) {
    const rawNames = [...new Set([...(c.scope.markets ?? []), ...(c.scope.venues ?? [])].map(marketLabel))];
    let scopePrefix = "";
    if (rawNames.length === 0) {
      scopePrefix = t("All markets");
    } else {
      const kept = rawNames.filter(name => !ownNames.has(name.trim().toLowerCase()));
      if (kept.length > 0) {
        scopePrefix = kept.length > 4 ? `${kept.slice(0, 4).join(", ")} +${kept.length - 4}` : kept.join(", ");
      }
    }
    const tfs = c.periods && c.periods.length ? ` · ${c.periods.map(p => p.timeframe).join(", ")}` : "";
    const bases = c.priceBases && c.priceBases.length > 1
      ? ` (${c.priceBases.map(b => basisLabel(b) || b).join(", ")})` : "";
    const kindText = `${datasetKindLabel(c.kind, null)}${tfs}${bases}`;
    const left = scopePrefix ? `${scopePrefix} · ${kindText}` : kindText;
    const isRef = REFERENCE_COVERAGE_KINDS.has(c.kind);
    const right = isRef && (!c.live || c.live === "none") ? "—" : liveModeLabel(c.live);
    const key = `${left}\0${right}`;
    if (seen.has(key)) continue;
    seen.add(key);
    rows.push({ left, right });
  }
  return rows;
}

export function isSecretFieldConfigured(
  itemName: string,
  configuredSecrets: string[] | undefined,
  keyConfigured: boolean | null | undefined,
  secretCount: number,
): boolean {
  if (Array.isArray(configuredSecrets)) return configuredSecrets.includes(itemName);
  return Boolean(keyConfigured) && secretCount === 1;
}

/** Return the local terminal status detail attached by a local-gateway source declaration, when present. */
export function terminalStatusOf(source: Pick<LiveSourceRow, "localGateway" | "mt5">): Mt5CachedStatus | null {
  return source.mt5 ?? null;
}

/** Hide setting fields already controlled by a source's declared local terminal status panel. */
export function visibleSourceSettings(
  schema: SettingSpec[],
  hasTerminalDetail = false,
): SettingSpec[] {
  if (hasTerminalDetail) {
    return schema.filter(
      item => item.name !== "terminalPath" && item.name !== "timezoneRule" && item.name !== "autoLaunchOnStartup",
    );
  }
  return schema;
}

export function buildSourceConfigurePayload(
  schema: SettingSpec[],
  initialValues: Record<string, Json>,
  draft: Record<string, string | boolean>,
  options?: { includeRequiredDefaults?: boolean },
): { values: Record<string, string | number | boolean | null>; error: string | null } {
  const values: Record<string, string | number | boolean | null> = {};
  for (const item of schema) {
    if (item.secret) {
      // IRON RULE: never submit untouched or empty secret fields (prevents clearing stored secrets).
      const raw = draft[item.name];
      if (typeof raw === "string" && raw.trim().length > 0) {
        values[item.name] = raw.trim();
      }
      continue;
    }

    const baseVal = initialValues[item.name] ?? item.default ?? null;
    const hasDraft = Object.prototype.hasOwnProperty.call(draft, item.name);
    if (item.type === "boolean") {
      const nextBool = hasDraft ? Boolean(draft[item.name]) : Boolean(baseVal);
      if (hasDraft && nextBool !== Boolean(baseVal)) {
        values[item.name] = nextBool;
      } else if (!hasDraft && options?.includeRequiredDefaults && item.required && baseVal !== null) {
        values[item.name] = Boolean(baseVal);
      }
      continue;
    }

    const rawText = hasDraft
      ? String(draft[item.name] ?? "")
      : (baseVal !== null && baseVal !== undefined ? String(baseVal) : "");
    const baseText = baseVal !== null && baseVal !== undefined ? String(baseVal) : "";

    if (item.type === "integer") {
      const trimmed = rawText.trim();
      if (!hasDraft) {
        if (options?.includeRequiredDefaults && item.required && trimmed !== "") {
          const parsed = Number(trimmed);
          if (Number.isInteger(parsed)) values[item.name] = parsed;
        }
        continue;
      }
      if (trimmed === "") {
        if (item.required) {
          return { values: {}, error: t("{label} must be an integer.", { label: t(item.label) }) };
        }
        if (baseText !== "") values[item.name] = null;
        continue;
      }
      const parsed = Number(trimmed);
      if (!Number.isInteger(parsed)) {
        return { values: {}, error: t("{label} must be an integer.", { label: t(item.label) }) };
      }
      if (item.name === "requestsPerMinute" && parsed < 1) {
        return { values: {}, error: t("Requests per minute must be a positive integer") };
      }
      const changed = baseVal === null || baseVal === undefined || parsed !== Number(baseVal);
      if (changed || (options?.includeRequiredDefaults && item.required)) {
        values[item.name] = parsed;
      }
      continue;
    }

    const trimmed = item.type === "choice" ? rawText : rawText.trim();
    if (!hasDraft) {
      if (options?.includeRequiredDefaults && item.required && trimmed !== "") {
        values[item.name] = trimmed;
      }
      continue;
    }
    if (trimmed !== baseText || (options?.includeRequiredDefaults && item.required && trimmed !== "")) {
      values[item.name] = trimmed || null;
    }
  }
  return { values, error: null };
}

export function sourceSettingsResetKey(
  source: Pick<LiveSourceRow, "source" | "settings">,
): string {
  const entries = Object.entries(source.settings.values ?? {}).sort(([a], [b]) => a.localeCompare(b));
  const secrets = [...(source.settings.configuredSecrets ?? [])].sort();
  return JSON.stringify([source.source.sourceId, entries, secrets]);
}
