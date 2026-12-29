import { allPages } from "./shared/pages";
import { pc } from "./shared/format";
import { ContractError, intlLocale } from "@talyx/sdk";
/* Quant object models, data-setting helpers, event hooks, and public-action API facade. */
import { t } from "./i18n";
import { useEffect, useRef } from "react";
import type { IconName, Json, ModuleContext } from "@talyx/sdk";
import type { ContractTypes as MarketTypes } from "../../market/public/ts/types";
import { createClient as developerClient } from "../../developer/public/ts/types";
import { createClient as createQuantClient } from "../public/ts/types";
import { route } from "./types";
import type { RestoredObject } from "./shared/restored";

export type ResearchKind = "signal" | "allocation" | "strategy" | "notebook";
export type Kind = ResearchKind | "factor" | "model" | "library";
export const PEER_KINDS: ResearchKind[] = ["signal", "allocation", "strategy", "notebook"];
export const KINDS: Record<Kind, {label: string; plural: string; icon: IconName}> = {
  signal: {label: t("Signal"), plural: t("Signals"), icon: "bars"},
  allocation: {label: t("Allocation"), plural: t("Allocations"), icon: "layers"},
  strategy: {label: t("Strategy"), plural: t("Strategies"), icon: "bolt"},
  notebook: {label: t("Notebook"), plural: t("Notebooks"), icon: "file"},
  factor: {label: t("Factor"), plural: t("Factors"), icon: "bars"},
  model: {label: t("Model"), plural: t("Models"), icon: "box"},
  library: {label: t("Library"), plural: t("Library"), icon: "bookmark"},
};

export type Instrument = NonNullable<NonNullable<MarketTypes["instruments.get"]["input"]["records"]>[number]>;
export type CoverageItem = {capability: string; available: {periods: string[]; earliest?: string | null; live?: string | boolean}; source: unknown; local: unknown};
export const TIMEFRAMES = ["1m", "2m", "5m", "10m", "15m", "20m", "30m", "1h", "4h", "6h", "8h", "12h", "1d"] as const;
export type Timeframe = typeof TIMEFRAMES[number];

/** An exact Market index identity; a run freezes its historical members at its cutoff. */
export interface IndexSelection { instrument: Instrument; asOf?: number }
/** An index whose source provides historical members. */
export type IndexMaterial = {index: Instrument; source: {name: string}; start: string | null; end: string | null; pointInTime?: boolean; note?: string | null};
/** A symbol entry in data settings: either a full Market instrument wrapper or a canonical symbol string (from presets/API). */
export type SymbolEntry = {instrument: Instrument} | string;
export type FilingDateMode = "strict" | "statutory_lag";
export interface RawFinancialSpec {
  alias: string;
  metric: string;
  source?: string | null;
  periodKind?: "TTM" | "FQ" | "FY" | "MRQ" | "YTD" | null;
}

/** One way of choosing the symbols: symbols, a research list (by id), a historical index or the code's own rule. Research may also choose adjusted or raw prices. */
export interface DataSettings {
  symbols?: {instrument: Instrument}[];
  list?: string;
  listId?: string;
  index?: IndexSelection;
  universe?: "code";
  candidates?: Pick<DataSettings, "symbols" | "list" | "index">;
  timeframe?: Timeframe;
  since?: string;
  until?: string;
  adjustment?: "split_dividend" | "split" | "raw";
  freezeId?: string | null;
  filingDateMode?: FilingDateMode | null;
  rawFinancials?: RawFinancialSpec[] | null;
  extras?: string[] | null;
  derivedSeries?: { provider: string; key: string; timeframe?: string | null; scope?: string | null; alias?: string | null }[] | null;
}
export const RESEARCH_KINDS: Kind[] = ["signal", "allocation"];

export function symbolEntryId(entry: SymbolEntry): string {
  return typeof entry === "string" ? entry : entry.instrument.instrumentId;
}
export function symbolEntryDisplay(entry: SymbolEntry): string {
  if (typeof entry === "string") {
    const colon = entry.indexOf(":");
    return colon >= 0 ? entry.slice(colon + 1) : entry;
  }
  return entry.instrument.displaySymbol || entry.instrument.symbol;
}
export function symbolEntryVenue(entry: SymbolEntry): string {
  if (typeof entry === "string") {
    const colon = entry.indexOf(":");
    return colon >= 0 ? entry.slice(0, colon) : "";
  }
  return entry.instrument.venueId || "";
}
export function symbolEntryInstrument(entry: SymbolEntry | undefined): Instrument | undefined {
  return entry !== undefined && typeof entry !== "string" ? entry.instrument : undefined;
}

/** Normalize DataSettings from backend responses (listId -> list, legacy start/end -> since/until). */
export function normalizeDataSettings(raw: unknown): DataSettings {
  if (!raw || typeof raw !== "object") return {};
  const rawData = raw as DataSettings & {start?: string; end?: string};
  return {
    ...rawData,
    ...(rawData.listId && !rawData.list ? {list: rawData.listId} : {}),
    ...(!rawData.since && typeof rawData.start === "string" && rawData.start ? {since: rawData.start} : {}),
    ...(!rawData.until && typeof rawData.end === "string" && rawData.end ? {until: rawData.end} : {}),
  };
}

const CELL_AXIS_LABELS: Record<string, string> = {
  lookback: t("Lookback"),
  covariance: t("Covariance"),
  objective: t("Objective"),
  risk_measure: t("Risk measure"),
  max_weight: t("Max weight"),
  min_weight: t("Min weight"),
  max_turnover: t("Turnover cap"),
  frequency: t("Frequency"),
  ew_half_life: t("EW half-life"),
  risk_aversion: t("Risk aversion"),
  borrow_pct: t("Short borrow rate (%/yr)"),
  margin_interest_pct: t("Margin interest (%/yr)"),
};

const CELL_AXIS_UNITS: Record<string, string> = {
  lookback: "d",
  max_weight: "%",
  min_weight: "%",
  max_turnover: "%",
  ew_half_life: "d",
  borrow_pct: t("%/yr"),
  margin_interest_pct: t("%/yr"),
};

const CELL_RESERVED_KEYS = new Set([
  "cell", "row", "col", "state", "error", "reportBuilt",
  "cagr", "sharpe", "vol", "maxDrawdown", "turnover", "weightsMove",
  "totalReturn", "trades", "sortino", "calmar", "winRate", "profitFactor",
  "overBenchmark", "costsAYear", "volatility", "rejected", "openAtEnd",
  "benchmarkCagr", "dailySharpe", "excessCagr", "annualCosts", "finalEquity", "equityChange",
]);

function formatAxisLabel(name: string, param?: Parameter, fallback?: string): string {
  if (param?.label) return param.label;
  if (fallback) return fallback;
  if (name.startsWith("group_max:")) return t("{group} max", {group: name.slice("group_max:".length)});
  return Object.hasOwn(CELL_AXIS_LABELS, name) ? CELL_AXIS_LABELS[name] : name;
}

function formatAxisValue(name: string, value: unknown, param?: Parameter): string {
  if (typeof value === "boolean") return value ? t("On") : t("Off");
  const unit = param?.unit ?? (name.startsWith("group_max:") ? "%" : (Object.hasOwn(CELL_AXIS_UNITS, name) ? CELL_AXIS_UNITS[name] : ""));
  const text = typeof value === "number" ? plain(value, 6) : String(value);
  return unit ? `${text}${unit}` : text;
}

/** Build a concise human-readable parameter summary for a sweep cell ("Fast 12 · Slow 40") from a run summary payload. */
export function formatSweepCellSummary(raw: Record<string, unknown>, parameters?: Parameter[]): string | null {
  const cellSummary = raw.cellSummary && typeof raw.cellSummary === "object" ? (raw.cellSummary as Record<string, unknown>) : null;
  const sweepSummary = raw.sweepSummary && typeof raw.sweepSummary === "object" ? (raw.sweepSummary as Record<string, unknown>) : null;
  const rawSettings = raw.settings && typeof raw.settings === "object" ? (raw.settings as Record<string, unknown>) : null;
  const params = rawSettings?.params && typeof rawSettings.params === "object" ? (rawSettings.params as Record<string, unknown>) : null;
  const rawAxes = Array.isArray(sweepSummary?.axes)
    ? sweepSummary.axes
    : Array.isArray(rawSettings?.axes)
      ? rawSettings.axes
      : null;

  const byName = new Map((parameters ?? []).map(p => [p.name, p]));
  const parts: string[] = [];

  if (rawAxes && rawAxes.length > 0) {
    for (const axis of rawAxes) {
      const name = typeof axis === "string"
        ? axis
        : axis && typeof axis === "object" && typeof (axis as {name?: unknown}).name === "string"
          ? String((axis as {name: string}).name)
          : "";
      if (!name) continue;
      const axisLabelOverride = axis && typeof axis === "object" && typeof (axis as {label?: unknown}).label === "string"
        ? String((axis as {label: string}).label)
        : undefined;
      const val = cellSummary?.[`param.${name}`] ?? cellSummary?.[name] ?? params?.[name];
      if (val == null) continue;
      const param = byName.get(name);
      parts.push(`${formatAxisLabel(name, param, axisLabelOverride)} ${formatAxisValue(name, val, param)}`);
    }
    if (parts.length) return parts.join(" · ");
  }

  if (cellSummary) {
    const paramKeys = Object.keys(cellSummary).filter(k => k.startsWith("param."));
    const keys = paramKeys.length
      ? paramKeys
      : Object.keys(cellSummary).filter(k => !CELL_RESERVED_KEYS.has(k));
    for (const key of keys) {
      const val = cellSummary[key];
      if (val == null || typeof val === "object") continue;
      const name = key.startsWith("param.") ? key.slice("param.".length) : key;
      const param = byName.get(name);
      parts.push(`${formatAxisLabel(name, param)} ${formatAxisValue(name, val, param)}`);
    }
    if (parts.length) return parts.join(" · ");
  }

  return null;
}

/**
 * Serialize `DataSettings` for `quant.update_object`:
 * - Explicitly sends `null` for inactive sibling universe keys so backend `_merge_settings` deletes stale keys.
 * - Normalizes `index` so `symbol` and `at` are populated alongside `instrument` for `FreezeService`.
 * - Clears stale `freezeId` whenever data settings are modified.
 */
export function serializeDataSettings(data: DataSettings): Record<string, unknown> {
  const activeList = data.list || data.listId;
  const active: "list" | "index" | "code" | "symbols" = activeList
    ? "list"
    : data.index
      ? "index"
      : data.universe === "code"
        ? "code"
        : "symbols";
  const out: Record<string, unknown> = {
    ...(data as Record<string, unknown>),
    freezeId: null,
    symbols: active === "symbols" ? (data.symbols ?? []) : null,
    list: active === "list" ? activeList : null,
    listId: null,
    index: active === "index" && data.index
      ? {
          ...data.index,
          symbol: data.index.instrument.instrumentId || data.index.instrument.symbol || data.index.instrument.displaySymbol,
          ...(data.index.asOf !== undefined ? {at: data.index.asOf} : {}),
        }
      : null,
    universe: active === "code" ? "code" : null,
    candidates: active === "code" ? data.candidates : null,
  };
  if (data.since !== undefined) out.start = data.since;
  if (data.until !== undefined) out.end = data.until;
  return out;
}

export interface AccountSettings {
  capital?: number;
  leverage?: number;
  fee?: {maker: number; taker: number};
  stockCommission?: {rate: number; perShare: number; minimum: number; maximumRate: number | null};
}
export type Scalar = number | boolean | string;
export type ParamValue = Scalar | Record<string, Scalar> | Record<string, Scalar>[];
/** Parameter declared via q.param / q.choice / q.pick / q.table / q.library_param. */
export interface Parameter {
  name: string;
  type: "int" | "float" | "bool" | "text" | "library" | "choice" | "pick" | "table";
  default: ParamValue;
  min: number | null;
  max: number | null;
  label: string;
  line: number;
  file?: string;
  step?: number | null;
  unit?: string | null;
  help?: string | null;
  group?: string | null;
  showIf?: Record<string, ParamValue | ParamValue[]> | null;
  options?: {value: ParamValue; label: string}[];
  kinds?: string[];
  multiple?: boolean;
  pinned?: "version" | "run";
  columns?: string[];
}
export interface ParameterError { line: number | null; message: string; file?: string }
export interface Parameters { parameters: Parameter[]; errors: ParameterError[] }

export type RunState = "preparing" | "running" | "cancel_requested" | "completed" | "failed" | "cancelled" | "interrupted";
export type RunStage = keyof typeof STAGES;
export interface DataLabel { symbols: string[]; timeframe: string | null; since: string | null; until: string | null; list: string | null; index: string | null; universe: "code" | null }
export interface Frame { file: string; path: string; line: number; function: string; text: string }
export interface RunError {
  stage: RunStage; code: string; message: string; details?: Record<string, unknown> | null; request?: DataLabel | null;
  type?: string; file?: string | null; line?: number | null; frames?: Frame[]; traceback?: string;
}
export interface Publication { sourceRunId: string; name: string; items: string[]; checks: number; versions: string[] }
export interface SweepSummary { metric: string; parameters: string[]; total: number; completed: number; failed: number; running: number; selected: number | null; selectedRunId: string | null }
export interface RunSummary {
  id: string; objectId: string; name: string; runKind: "run" | "single" | "publish" | "sweep" | "walk_forward" | "notebook_backtest";
  mode: "run" | "single" | "quick" | "publish" | "sweep" | "walk_forward"; publish: Publication | null;
  sweep: SweepSummary | null;
  state: RunState; stage: RunStage; createdAt: number; endedAt: number | null;
  message: string | null; error: RunError | null; params: Record<string, ParamValue>;
  parameterDiff: Record<string, {before: ParamValue | null; after: ParamValue | null}>; data: DataLabel;
  metrics: Record<string, number>; numbers?: Record<string, unknown>; starred: boolean; note: string; codeDigest: string | null;
}
export interface RunSource { instrument: Instrument; series: {timeframe: string}; nativeInstrument: string }
export interface RunView {
  workspaceId: string; editableObjectId: string | null; objectKind: ResearchKind; number: number; reportBuilt: boolean;
  cell?: number | null; cellLabel?: string | null;
  calcEpoch?: number | null; legacyCalc?: boolean;
  id: string; objectId: string; state: RunState; error: RunError | null; data: {sources: RunSource[]} | null;
  result: import("./types").ResearchResult | null; summary: RunSummary;
}

/** A library snapshot reference attached to a research object. */
export interface ObjectRef {
  name?: string;
  param?: string;
  itemId: string;
  itemName?: string | null;
  versionId: string;
  version: number;
  kind?: string;
  latestVersionId?: string | null;
  latestVersion?: number | null;
}

/** Legacy v0.3 archive notice metadata emitted by GET /home or read_object not_found. */
export interface LegacyArchiveInfo {
  hasLegacyArchive: boolean;
  archivePath: string;
  manifestPath?: string | null;
}

export interface Preset {
  id: string;
  kind: ResearchKind;
  name?: string;
  label: string;
  description: string;
  shortParameter?: string | null;
  formula?: string;
  mode?: string;
}

export interface ObjectSummary {
  id: string;
  objectId?: string;
  kind: Kind;
  name: string;
  folder: string | null;
  mode?: string | null;
  preset: Preset | null;
  workspaceId: string;
  version: number;
  createdAt: number;
  updatedAt: number;
  lastRun: RunSummary | null;
  representativeRun?: Record<string, unknown> | null;
  latestRun?: Record<string, unknown> | null;
}

/** Row returned by list_objects / home for all-objects and home recent tables. */
export interface ObjectRow extends ObjectSummary {
  inThisWorkspace: boolean; workspace: string | null; runsCount: number; changedAt: number; checks: {passed: number; total: number} | null;
  representative: {run: string | null; number: number | null; how: "published" | "starred" | "latest_successful" | "none"; version?: string | null; note?: string | null};
  keyNumbers: Record<string, number | string | null> | null; library: {versions: {versionId: string; version: number; state: string; auto: boolean}[]; text: string} | null;
  cells?: number | null; reads?: string | null;
}
export interface ObjectList {
  kinds: {kind: Kind; count: number; creatable: boolean}[];
  folders: {kind: Kind; name: string; count: number}[];
  items: ObjectSummary[];
}
export interface ResearchPatch {
  data?: DataSettings;
  params?: Record<string, unknown>;
  formula?: string;
  universeCode?: string;
  run?: Record<string, unknown>;
  mode?: string;
  writeAsCode?: boolean;
  libraryInputs?: Record<string, string | null>;
}
export interface ObjectDetail extends ObjectSummary, Parameters {
  projectDigest?: string;
  directory?: string | null;
  entry: string;
  entryUri: string;
  settings: {
    data: DataSettings;
    params: Record<string, ParamValue>;
    account: AccountSettings;
    fromRun?: {runId: string; cell?: number | null};
    mode?: "formula" | "code";
    formula?: string;
    run?: Record<string, unknown>;
  };
  refs?: ObjectRef[];
  libraryInputs?: Record<string, string | null>;
  hasCode?: boolean;
  developer: {projectId: string; contextId: string} | null;
}

export interface DataDefaults {
  canShort: {allowed: boolean; blockedBy: string[]};
  instruments: {instrumentId: string; symbol: string; venue: string; venueLabel: string; marketType: string; assetClass: string; quote: string; timeframe: string; history: CoverageItem}[];
  account: {currency: string; capital: number; leverage: number; fee: {maker: number; taker: number} | null; defaults: {capital: number; leverage: number; fee: {maker: number; taker: number} | null}};
  strategy?: Pick<
    import("./strategy/api").RunSettingsView,
    "defaults" | "kind" | "applicable" | "commission" | "markets" | "currencies" | "isMultiMarket" | "isMultiCurrency" | "capabilities" | "strategyCapabilities" | "reportProjection" | "notes"
  >;
  market?: string;
  markets?: string[];
  currencies?: string[];
  isMultiMarket?: boolean;
  isMultiCurrency?: boolean;
  timezone?: string;
  dayStart?: string;
  fill?: string;
  shorting?: boolean;
  costs?: Record<string, unknown>;
  exchange?: Record<string, unknown>;
  capabilities?: Record<string, unknown>;
  reportProjection?: import("./strategy/api").ReportProjection;
  notes?: string[];
}

export type SweepMetric = "totalReturn" | "dailySharpe" | "finalEquity" | "equityChange" | "winRate" | "orders";
export interface SweepRange { from: number; to: number; step: number }
export interface SweepCase { index: number; params: Record<string, number>; runId: string | null; state: "queued" | RunState; metrics: Record<string, number> | null; message: string | null }
export interface SweepDetail {
  runId: string; objectId: string; state: RunState; metric: SweepMetric; ranges: {name: string; type: "int" | "float"; values: number[]}[];
  cases: SweepCase[]; selected: number | null; selectedRunId: string | null; bestIndex: number | null; metrics: SweepMetric[];
}
export interface RunPage { items: RunSummary[]; total: number; offset: number; nextOffset: number | null }
export interface Comparison {
  current: RunSummary; previous: RunSummary; metrics: Record<string, {current: number | null; previous: number | null; difference: number | null}>;
  parameterDiff: Record<string, {before: ParamValue | null; after: ParamValue | null}>; codeChanged: boolean; dataChanged: boolean;
  dataDiff: {current: DataLabel; previous: DataLabel};
}

export interface ResearchListSummary { id: string; name: string; count: number; createdAt: number; updatedAt: number }
export interface ResearchList extends ResearchListSummary { members: {instrument: Instrument; displaySymbol: string; venue: string}[] }

export type LibraryKind = "allocation" | "signal" | "strategy_returns";
export type LibraryState = "updating" | "failed" | "expired" | "delisted" | "fixed";
export interface LibraryVersionSummary {
  versionId: string; itemId: string; name: string; kind: LibraryKind; version: number; state: LibraryState;
  objectId: string | null; runId: string | null; workspaceId: string | null; createdAt: number; updatedAt: number;
  cursor: number | null; misses: number; failure: {code: string; message: string; at?: number} | null; retryAfter: number | null;
  rows: number; firstDatetime: number | null; lastDatetime: number | null; lastAvailableAt: number | null; fields: string[]; timeframe: string | null;
  occupiedBy: {owner_id: string; workspace_id: string | null}[]; superseded: boolean;
  origin: {objectId: string | null; runId: string | null; objectName: string | null; objectKind: Kind | null} | null;
}
export interface LibraryItemSummary { itemId: string; name: string; kind: LibraryKind; createdAt: number; versions: number; latest: LibraryVersionSummary }
export type CheckMetrics = Record<string, number | null> & {updatedAt: number};
export interface LibraryVersion extends LibraryVersionSummary {
  checks: Record<string, CheckMetrics>; parameters: Record<string, ParamValue>; data: (DataSettings & {listName?: string}) | null;
  calendar: {calendarId: string; sessionScope: string; timezone: string; annualization: number} | null;
  code: {entry: string; digest: string} | null; hasReport: boolean;
  publication: {name: string; kind: LibraryKind; field?: string; path?: string} | null;
}

export const TERMINAL: RunState[] = ["completed", "failed", "cancelled", "interrupted"];
export const active = (run: {state: RunState}) => !TERMINAL.includes(run.state);

/** A Windows or POSIX folder path as a file URI. */
export const pathUri = (path: string) =>
  "file:///" + path.replaceAll("\\", "/").replace(/^\/+/, "").split("/").map((part, index) => index === 0 && /^[A-Za-z]:$/.test(part) ? part : encodeURIComponent(part)).join("/");

const toResearchKind = (kind: Kind): ResearchKind =>
  kind === "factor" || kind === "model" ? "signal" : kind === "library" ? "strategy" : kind;

/** Normalize a backend parameter declaration (q.param/q.choice/q.pick/q.table) to frontend Parameter. */
export function normalizeParameter(raw: Record<string, unknown>): Parameter {
  const rawKind = String(raw.kind ?? raw.type ?? "param");
  const def = (raw.default ?? "") as ParamValue;
  const min = typeof raw.min === "number" ? raw.min : null;
  const max = typeof raw.max === "number" ? raw.max : null;
  const step = typeof raw.step === "number" ? raw.step : null;
  let type: Parameter["type"];
  if (rawKind === "choice") type = "choice";
  else if (rawKind === "pick") type = "pick";
  else if (rawKind === "table") type = "table";
  else if (rawKind === "library") type = "library";
  else if (rawKind === "int" || rawKind === "float" || rawKind === "bool" || rawKind === "text") type = rawKind;
  else if (typeof def === "boolean") type = "bool";
  else if (typeof def === "string") type = "text";
  else if (typeof def === "number") {
    const isInt = Number.isInteger(def) && (step === null || Number.isInteger(step)) && (min === null || Number.isInteger(min)) && (max === null || Number.isInteger(max));
    type = isInt ? "int" : "float";
  } else {
    type = "text";
  }
  const rawOptions = Array.isArray(raw.options) ? raw.options : undefined;
  const options = rawOptions?.map(item =>
    item !== null && typeof item === "object" && "value" in item
      ? {value: (item as {value: ParamValue}).value, label: String((item as {label?: unknown}).label ?? (item as {value: ParamValue}).value)}
      : {value: item as ParamValue, label: String(item)},
  );
  return {
    name: String(raw.name ?? ""),
    type,
    default: def,
    min,
    max,
    step,
    label: String(raw.label ?? raw.name ?? ""),
    line: typeof raw.line === "number" ? raw.line : 0,
    file: typeof raw.file === "string" ? raw.file : undefined,
    unit: typeof raw.unit === "string" ? raw.unit : null,
    help: typeof raw.help === "string" ? raw.help : null,
    group: typeof raw.group === "string" ? raw.group : null,
    showIf: raw.showIf && typeof raw.showIf === "object" ? (raw.showIf as Parameter["showIf"]) : null,
    options,
    kinds: Array.isArray(raw.kinds) ? raw.kinds.map(String) : undefined,
    multiple: typeof raw.multiple === "boolean" ? raw.multiple : undefined,
    columns: Array.isArray(raw.columns) ? raw.columns.map(String) : undefined,
  };
}

function normalizeRunBrief(raw: Record<string, unknown> | null | undefined, objectId: string): RunSummary | null {
  if (!raw || typeof raw !== "object") return null;
  const id = String(raw.runId ?? raw.id ?? "");
  if (!id) return null;
  const numbers = (raw.numbers ?? raw.metrics ?? {}) as Record<string, unknown>;
  const metrics: Record<string, number> = {};
  for (const [k, v] of Object.entries(numbers)) if (typeof v === "number") metrics[k] = v;
  const state = (raw.state ?? "completed") as RunState;
  const runKind = (raw.runKind ?? "single") as RunSummary["runKind"];
  return {
    id,
    objectId,
    name: String(raw.name ?? `#${raw.number ?? ""}`),
    runKind,
    mode: runKind === "sweep" ? "sweep" : runKind === "walk_forward" ? "walk_forward" : "single",
    publish: null,
    sweep: null,
    state,
    stage: (raw.stage ?? "backtest") as RunStage,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : 0,
    endedAt: typeof raw.endedAt === "number" ? raw.endedAt : null,
    message: typeof raw.message === "string" ? raw.message : null,
    error: (raw.error ?? null) as RunError | null,
    params: (raw.params ?? {}) as Record<string, ParamValue>,
    parameterDiff: {},
    data: {symbols: [], timeframe: null, since: null, until: null, list: null, index: null, universe: null},
    metrics,
    numbers,
    starred: Boolean(raw.starred),
    note: typeof raw.note === "string" ? raw.note : "",
    codeDigest: null,
  };
}

/** Normalize a backend ObjectSummary (public action payload) into frontend ObjectSummary/ObjectRow. */
export function normalizeObjectSummary(raw: Record<string, unknown>, currentWorkspaceId?: string | null): ObjectRow {
  const id = String(raw.objectId ?? raw.id ?? "");
  const kind = (raw.kind ?? "strategy") as Kind;
  const workspaceId = String(raw.workspaceId ?? "");
  const repRaw = (raw.representativeRun ?? null) as Record<string, unknown> | null;
  const latestRaw = (raw.latestRun ?? null) as Record<string, unknown> | null;
  const lastRun = normalizeRunBrief(latestRaw ?? repRaw, id);
  const repNumbers = (repRaw?.numbers ?? latestRaw?.numbers ?? null) as Record<string, number | string | null> | null;
  const updatedAt = typeof raw.updatedAt === "number" ? raw.updatedAt : typeof raw.createdAt === "number" ? raw.createdAt : 0;
  return {
    id,
    objectId: id,
    kind,
    name: String(raw.name ?? ""),
    folder: typeof raw.folder === "string" ? raw.folder : null,
    mode: typeof raw.mode === "string" ? raw.mode : null,
    preset: (raw.preset ?? null) as Preset | null,
    workspaceId,
    version: typeof raw.version === "number" ? raw.version : 1,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : updatedAt,
    updatedAt,
    lastRun,
    representativeRun: repRaw,
    latestRun: latestRaw,
    inThisWorkspace: currentWorkspaceId ? workspaceId === currentWorkspaceId : true,
    workspace: workspaceId || null,
    runsCount: typeof raw.runsCount === "number" ? raw.runsCount : repRaw || latestRaw ? 1 : 0,
    changedAt: updatedAt,
    checks: null,
    representative: {
      run: repRaw ? String(repRaw.runId ?? repRaw.id ?? "") || null : null,
      number: typeof repRaw?.number === "number" ? repRaw.number : null,
      how: repRaw ? (repRaw.published ? "published" : repRaw.starred ? "starred" : "latest_successful") : "none",
      version: typeof repRaw?.version === "string" ? repRaw.version : null,
      note: typeof repRaw?.note === "string" ? repRaw.note : null,
    },
    keyNumbers: repNumbers,
    library: raw.library && typeof raw.library === "object" ? (raw.library as ObjectRow["library"]) : null,
    cells: typeof raw.cells === "number" ? raw.cells : null,
    reads: typeof raw.reads === "string" ? raw.reads : null,
  };
}

/** Normalize backend ObjectSummary + optional read_object(part="options") into frontend ObjectDetail. */
export function normalizeObjectDetail(raw: Record<string, unknown>, options?: Record<string, unknown> | null): ObjectDetail {
  const base = normalizeObjectSummary(raw);
  const directory = typeof raw.directory === "string" ? raw.directory : null;
  const entry = typeof raw.entry === "string" ? raw.entry : base.kind === "strategy" ? "strategy.py" : base.kind === "notebook" ? "notebook.ipynb" : "signal.py";
  const entryUri = typeof raw.entryUri === "string" && raw.entryUri
    ? raw.entryUri
    : directory
      ? new URL(entry.split("/").map(encodeURIComponent).join("/"), pathUri(directory) + "/").href
      : "";
  const rawSettings = (raw.settings && typeof raw.settings === "object" ? raw.settings : {}) as Record<string, unknown>;
  const data = normalizeDataSettings(rawSettings.data);
  const params = (rawSettings.params && typeof rawSettings.params === "object" ? rawSettings.params : {}) as Record<string, ParamValue>;
  const account = (rawSettings.account && typeof rawSettings.account === "object" ? rawSettings.account : {}) as AccountSettings;
  const run = (rawSettings.run && typeof rawSettings.run === "object" ? rawSettings.run : undefined) as Record<string, unknown> | undefined;
  const mode = (raw.mode ?? rawSettings.mode) as "formula" | "code" | undefined;
  const formula = typeof rawSettings.formula === "string" ? rawSettings.formula : undefined;

  const rawParams = Array.isArray(options?.parameters)
    ? (options!.parameters as Record<string, unknown>[])
    : Array.isArray(raw.parameters)
      ? (raw.parameters as Record<string, unknown>[])
      : [];
  const rawErrors = Array.isArray(options?.codeErrors)
    ? (options!.codeErrors as ParameterError[])
    : Array.isArray(raw.codeErrors)
      ? (raw.codeErrors as ParameterError[])
      : Array.isArray(raw.errors)
        ? (raw.errors as ParameterError[])
        : [];
  const refs = Array.isArray(raw.refs) ? (raw.refs as ObjectRef[]) : [];
  const libraryInputs = (raw.libraryInputs && typeof raw.libraryInputs === "object" ? raw.libraryInputs : {}) as Record<string, string | null>;

  return {
    ...base,
    projectDigest: raw.projectDigest as string,
    directory,
    entry,
    entryUri,
    settings: {data, params, account,
      ...(rawSettings.fromRun ? {fromRun: rawSettings.fromRun as ObjectDetail["settings"]["fromRun"]} : {}),
      ...(mode ? {mode} : {}), ...(formula !== undefined ? {formula} : {}), ...(run ? {run} : {})},
    parameters: rawParams.map(normalizeParameter),
    errors: rawErrors,
    refs,
    libraryInputs,
    hasCode: mode === "formula" ? false : base.kind !== "notebook",
    developer: (raw.developer ?? null) as ObjectDetail["developer"],
  };
}

/** Extract legacyArchive info from a ContractError's details when read_object fails with not_found. */
export function legacyArchiveFromError(error: unknown): LegacyArchiveInfo | null {
  if (!error || typeof error !== "object") return null;
  const details = error instanceof ContractError
    ? error.value.details
    : ((error as {value?: {details?: unknown}; details?: unknown}).value?.details
      ?? (error as {details?: unknown}).details);
  if (!details || typeof details !== "object") return null;
  const info = (details as {legacyArchive?: unknown}).legacyArchive;
  if (!info || typeof info !== "object") return null;
  const rec = info as Record<string, unknown>;
  if (!rec.hasLegacyArchive) return null;
  return {
    hasLegacyArchive: true,
    archivePath: String(rec.archivePath ?? "user/module-files/quant/archive-v0.3"),
    manifestPath: typeof rec.manifestPath === "string" ? rec.manifestPath : null,
  };
}

export const api = (ctx: ModuleContext) => {
  const quant = createQuantClient(ctx);
  const currentWorkspace = () => ctx.workspace.identity.get()?.workspaceId ?? null;

  const loadOptions = async (id: string, kind: Kind): Promise<Record<string, unknown> | null> => {
    if (kind === "notebook" || kind === "library") return null;
    return (await quant.read_object({objectId: id, part: "options"})) as Record<string, unknown>;
  };

  return {
    universe: async (base: ObjectDetail) => {
      let cursor: string | undefined;
      let source: string | null = null;
      do {
        const page = await quant.read_object({objectId: base.id, part: "code", cursor});
        if (page.projectDigest !== base.projectDigest || page.version !== base.version) throw new Error(t("The project changed while reading."));
        for (const row of page.files as {file: string; text: string}[]) {
          if (row.file === "universe.py") source = (source ?? "") + row.text;
        }
        cursor = page.nextOffset == null ? undefined : String(page.nextOffset);
      } while (cursor);
      return source;
    },
    validateUniverse: async (objectId: string, code: string) => {
      const checked = await quant.validate_object({objectId, mode: "universe", code});
      if (!checked.valid) {
        const error = (checked.errors as ParameterError[])[0];
        throw new Error(t("Line {line}: {message}", {line: error.line ?? "", message: error.message}));
      }
    },
    convertCopy: (id: string) => quant.create_object({kind: "signal", copyOf: id, writeAsCode: true}),
    list: async (input: {kind?: Kind; all?: boolean; query?: string}): Promise<ObjectList> => {
      const read = (cursor?: string) => quant.list_objects({
        cursor,
        scope: input.all ? "all" : "workspace",
        kind: input.kind && input.kind !== "library" ? toResearchKind(input.kind) : undefined,
        query: input.query || undefined,
        limit: 200,
      });
      const ws = currentWorkspace();
      const res = await read();
      const items = (await allPages(async cursor => cursor ? read(cursor) : res)).map(item => normalizeObjectSummary(item as Record<string, unknown>, ws));
      const counts = res.counts ?? {};
      const kinds: ObjectList["kinds"] = [
        ...PEER_KINDS.map(kind => ({kind, count: counts[kind] ?? items.filter(i => i.kind === kind).length, creatable: true})),
        {kind: "library", count: 0, creatable: false},
      ];
      const rawFolders = (res.folders ?? []) as {kind?: string; name?: string; count?: number}[];
      const folders = rawFolders.map(f => ({
        kind: (f.kind ?? "strategy") as Kind,
        name: String(f.name ?? ""),
        count: typeof f.count === "number" ? f.count : items.filter(i => i.kind === f.kind && i.folder === f.name).length,
      }));
      return {kinds, folders, items};
    },
    createFolder: (kind: Kind, name: string) =>
      quant.manage_folders({op: "create", kind: toResearchKind(kind), name}) as Promise<{kind: Kind; name: string}>,
    renameFolder: (kind: Kind, from: string, name: string) =>
      quant.manage_folders({op: "rename", kind: toResearchKind(kind), fromName: from, name}),
    deleteFolder: (kind: Kind, name: string) =>
      quant.manage_folders({op: "delete", kind: toResearchKind(kind), name}),
    create: async (kind: Kind, folder?: string | null, preset?: string): Promise<ObjectDetail> => {
      const targetKind = toResearchKind(kind);
      // Let backend preset metadata supply the canonical lookback window (2Y for bar presets, 3d/7d for tick presets).
      const effectivePreset = preset ?? (targetKind === "strategy" ? "strategy_ma_cross" : undefined);
      const created = await quant.create_object({
        kind: targetKind,
        ...(folder ? {folder} : {}),
        ...(effectivePreset ? {preset: effectivePreset} : {}),
      });
      const id = created.objectId;
      const options = await loadOptions(id, targetKind);
      return normalizeObjectDetail(created as Record<string, unknown>, options);
    },
    presets: async (): Promise<{items: Preset[]}> => {
      const res = await quant.read_resources({part: "presets"});
      const rawItems = Array.isArray(res.items) ? (res.items as Record<string, unknown>[]) : [];
      const items: Preset[] = rawItems.map(item => {
        const id = String(item.id ?? "");
        const label = String(item.label ?? item.name ?? id);
        return {
          ...(item as unknown as Preset),
          id,
          name: typeof item.name === "string" ? item.name : label,
          label,
          description: typeof item.description === "string" ? item.description : "",
        };
      });
      return {items};
    },
    copy: async (id: string, kind: Kind = "strategy"): Promise<ObjectDetail> => {
      const created = await quant.create_object({kind: toResearchKind(kind), copyOf: id});
      const options = await loadOptions(created.objectId, created.kind);
      return normalizeObjectDetail(created as Record<string, unknown>, options);
    },
    open: async (id: string): Promise<ObjectDetail> => {
      const summary = (await quant.read_object({objectId: id, part: "summary"})) as Record<string, unknown>;
      const kind = (summary.kind ?? "strategy") as Kind;
      const options = await loadOptions(id, kind);
      return normalizeObjectDetail(summary, options);
    },
    read: async (id: string): Promise<ObjectDetail> => {
      const summary = (await quant.read_object({objectId: id, part: "summary"})) as Record<string, unknown>;
      const kind = (summary.kind ?? "strategy") as Kind;
      const options = await loadOptions(id, kind);
      return normalizeObjectDetail(summary, options);
    },
    update: async (item: ObjectSummary, input: {name?: string; folder?: string | null}): Promise<ObjectSummary> => {
      const updated = await quant.update_object({
        objectId: item.id, expectedVersion: item.version,
        ...(input.name !== undefined ? {name: input.name} : {}),
        ...(input.folder !== undefined ? {folder: input.folder} : {}),
      });
      return normalizeObjectSummary(updated as Record<string, unknown>, currentWorkspace());
    },
    remove: (id: string) => quant.delete_object({objectId: id}),
    settings: async (base: ObjectDetail, input: ResearchPatch): Promise<ObjectDetail> => {
      const {data, ...fields} = input;
      const updated = await quant.update_object({
        objectId: base.id, expectedVersion: base.version, expectedProjectDigest: base.projectDigest,
        ...fields, ...(data !== undefined ? {data: serializeDataSettings(data)} : {}),
      });
      return normalizeObjectDetail(updated as Record<string, unknown>, {parameters: base.parameters, codeErrors: base.errors});
    },
    parameters: async (id: string, content: string): Promise<Parameters> => {
      const res = await quant.validate_object({mode: "code", objectId: id, code: content});
      const rawParams = Array.isArray(res.parameters) ? (res.parameters as Record<string, unknown>[]) : [];
      const rawErrors = Array.isArray(res.errors)
        ? (res.errors as ParameterError[])
        : Array.isArray(res.codeErrors)
          ? (res.codeErrors as ParameterError[])
          : [];
      return {parameters: rawParams.map(normalizeParameter), errors: rawErrors};
    },
    defaults: async (id: string): Promise<DataDefaults> => {
      const res = (await quant.read_object({objectId: id, part: "data_defaults"})) as Record<string, unknown>;
      const def = res.defaults as {
        market: string;
        markets?: string[];
        currencies?: string[];
        isMultiMarket?: boolean;
        isMultiCurrency?: boolean;
        run: import("./strategy/api").RunSettings;
        kind: import("./strategy/api").MarketKind;
        applicable: import("./strategy/api").RunSettingsView["applicable"];
        commission: import("./strategy/api").RunSettingsView["commission"];
        capabilities?: Record<string, unknown>;
        strategyCapabilities?: import("./strategy/capabilities").StrategyCapabilities;
        reportProjection?: import("./strategy/api").ReportProjection;
        notes?: string[];
        timezone?: string;
        dayStart?: string;
      };
      const {currency, capital, exchange, costs, fill, shorting} = def.run;
      const account = {capital, leverage: exchange.leverage, fee: null};
      return {
        canShort: {allowed: def.applicable.shorting, blockedBy: []},
        instruments: [],
        account: {...account, currency, defaults: account},
        market: def.market,
        markets: def.markets,
        currencies: def.currencies,
        isMultiMarket: def.isMultiMarket,
        isMultiCurrency: def.isMultiCurrency,
        timezone: def.timezone,
        dayStart: def.dayStart,
        fill,
        shorting: shorting === "allowed",
        costs,
        exchange,
        capabilities: def.capabilities,
        reportProjection: def.reportProjection,
        notes: def.notes,
        strategy: {
          defaults: def.run,
          applicable: def.applicable,
          kind: def.kind,
          commission: def.commission,
          markets: def.markets,
          currencies: def.currencies,
          isMultiMarket: def.isMultiMarket,
          isMultiCurrency: def.isMultiCurrency,
          capabilities: def.capabilities,
          strategyCapabilities: def.strategyCapabilities,
          reportProjection: def.reportProjection,
          notes: def.notes,
        },
      };
    },
    run: async (runId: string, cell?: number | null): Promise<RunView> => {
      const summary = (await quant.read_run({runId, part: "summary", ...(cell != null ? {cell} : {})})) as Record<string, unknown>;
      const objectId = String(summary.objectId ?? "");
      const norm = normalizeRunBrief(summary, objectId)!;
      return {
        id: norm.id, objectId, state: norm.state, error: norm.error, data: null, result: null, summary: norm,
        workspaceId: summary.workspaceId as string, editableObjectId: summary.editableObjectId as string | null,
        objectKind: summary.objectKind as ResearchKind, number: summary.number as number,
        reportBuilt: summary.reportBuilt === true,
        cell: typeof summary.cell === "number" ? summary.cell : cell ?? null,
        cellLabel: cell != null ? formatSweepCellSummary(summary) : null,
        calcEpoch: typeof summary.calcEpoch === "number" ? summary.calcEpoch : null,
        legacyCalc: summary.legacyCalc === true,
      };
    },
    cancel: (runId: string) => quant.manage_run({op: "cancel", runId}) as unknown as Promise<RunSummary>,
    annotate: (runId: string, input: {note?: string; starred?: boolean}) =>
      quant.manage_run({op: "annotate", runId, ...input}) as unknown as Promise<RunSummary>,
    apply: (runId: string, base: ObjectDetail, cell?: number | null) =>
      quant.manage_run({op: "apply", runId, expectedVersion: base.version, expectedProjectDigest: base.projectDigest,
        ...(cell != null ? {cell} : {})}) as unknown as Promise<RestoredObject>,
    library: (query?: string) => route<{items: LibraryItemSummary[]}>(ctx, "GET", "/library", query ? {query} : {}),
    libraryVersion: async (versionId: string): Promise<LibraryVersion> => {
      const res = await quant.read_library({versionId, part: "summary"});
      const ver = (res.selectedVersion ?? {}) as Record<string, unknown>;
      const item = (res.item ?? {}) as Record<string, unknown>;
      return {
        ...(ver as unknown as LibraryVersion),
        versionId: String(ver.versionId ?? versionId),
        itemId: String(ver.itemId ?? item.itemId ?? ""),
        name: String(item.name ?? ver.name ?? ""),
      };
    },
    // Research lists via read_resources + write_research_list
    lists: async (): Promise<{items: ResearchListSummary[]}> => {
      const res = await quant.read_resources({part: "research_lists", limit: 200});
      return {items: Array.isArray(res.items) ? (res.items as ResearchListSummary[]) : []};
    },
    readList: async (listId: string): Promise<ResearchList> => {
      const res = (await quant.read_resources({part: "research_lists", listId})) as Record<string, unknown>;
      return res as unknown as ResearchList;
    },
    createList: async (name: string, members: {instrument: Instrument}[] = []): Promise<ResearchList> => {
      const symbols = members.map(m => m.instrument.instrumentId);
      const res = await quant.write_research_list({op: "create", name, symbols});
      return res as unknown as ResearchList;
    },
    createListFromWatchlist: async (watchlistId: string, name?: string): Promise<ResearchList> => {
      const res = await quant.write_research_list({op: "create", fromWatchlist: watchlistId, ...(name ? {name} : {})});
      return res as unknown as ResearchList;
    },
    updateList: async (listId: string, input: {name?: string; members?: {instrument: Instrument}[]}): Promise<ResearchList> => {
      const symbols = input.members ? input.members.map(m => m.instrument.instrumentId) : undefined;
      const res = await quant.write_research_list({
        op: "update",
        listId,
        ...(input.name !== undefined ? {name: input.name} : {}),
        ...(symbols !== undefined ? {symbols} : {}),
      });
      return res as unknown as ResearchList;
    },
    deleteList: (listId: string) => quant.write_research_list({op: "delete", listId}),
    commonCode: async (): Promise<{directory: string; files: string[]}> => {
      const res = await quant.read_resources({part: "common_code"});
      return {
        directory: String(res.rootPath ?? ""),
        files: Array.isArray(res.files) ? res.files.map(String) : [],
      };
    },
    openCommonCode: async (): Promise<{directory: string; projectId: string; contextId: string}> => {
      const info = await quant.read_resources({part: "common_code"});
      const directory = String(info.rootPath ?? "");
      const dev = developerClient(ctx);
      const opened = await dev["projects.open"]({directory, name: t("Common code")});
      return {directory, projectId: opened.projectId, contextId: opened.contextId};
    },
  };
};

/**
 * Open the shared common code folder in Developer: its first .py file when present,
 * otherwise the folder itself.
 */
export async function openCommonCode(ctx: ModuleContext, clientApi: Api) {
  const info = await clientApi.commonCode();
  if (!info.directory) return;
  try {
    await developerClient(ctx)["projects.open"]({directory: info.directory, name: t("Common code")});
  } catch (reason) {
    // Opening the folder target still succeeds if project registration is already active; log unexpected failures.
    if (!(reason instanceof ContractError && reason.code === "conflict")) {
      console.warn("Opening common code project registration failed:", reason);
    }
  }
  const first = info.files.find(file => file.endsWith(".py")) ?? info.files[0];
  if (first !== undefined) {
    const uri = new URL(first.split("/").map(encodeURIComponent).join("/"), pathUri(info.directory) + "/").href;
    await ctx.platform.panels.openTarget({module: "developer", panelType: "main", objectId: `file:${uri}`});
    return;
  }
  await ctx.platform.panels.openTarget({module: "developer", panelType: "main", objectId: `folder:${info.directory}`});
}
export type Api = ReturnType<typeof api>;

/** Numbers as people write them: grouped, no exponent, at most `digits` decimals. */
export function plain(value: number, digits = 8): string {
  return value.toLocaleString("en-US", {maximumFractionDigits: digits, useGrouping: false});
}
export const percent = (value: number | null | undefined, digits = 2) =>
  typeof value === "number" && Number.isFinite(value) ? pc(value, digits) : "—";

const STAGES = {
  queued: t("Queued"),
  preparing: t("Preparing data"),
  fetching_bars: t("Fetching prices"),
  fetching_factors: t("Fetching adjustment factors"),
  fetching_magnifier: t("Fetching intrabar prices"),
  fetching_ticks: t("Fetching real ticks"),
  fetching_limits: t("Fetching trading rules"),
  fetching_corporate_actions: t("Fetching corporate actions"),
  fetching_classification: t("Fetching industry classifications"),
  fetching_financials: t("Fetching financials"),
  fetching_shares: t("Fetching share counts"),
  fetching_st: t("Fetching ST flags"),
  fetching_aux: t("Fetching auxiliary data"),
  running: t("Running"),
  loading: t("Loading data"),
  simulating: t("Backtesting"),
  writing: t("Saving results"),
  check: t("Checking the settings"),
  code: t("Saving code"),
  data: t("Fetching data"),
  environment: t("Preparing environment"),
  backtest: t("Backtesting"),
  sweep: t("Running sweep"),
  walk_forward: t("Running walk-forward"),
  run: t("Running the code"),
  history: t("Reading the values"),
  checks: t("Checking"),
  commit: t("Publishing snapshot"),
};
export function runStageText(stage?: string | null): string {
  return stage && Object.hasOwn(STAGES, stage) ? STAGES[stage as RunStage] : t("Running");
}

/** What a run is doing or how it ended, in words. */
export function runStatus(run: {state: RunState; stage?: RunStage}): string {
  if (run.state === "preparing" || run.state === "running") return runStageText(run.stage);
  return {cancel_requested: t("Cancelling"), completed: t("Completed"), failed: t("Failed"), cancelled: t("Cancelled"), interrupted: t("Interrupted")}[run.state];
}

const DAY = 86_400_000;
/** The last whole UTC day: today's bars are not complete yet, so a range ending today would miss data. */
export const lastFullDay = () => new Date(Date.now() - DAY).toISOString().slice(0, 10);
/** The start date `months` back from today (UTC). */
export function monthsBack(months: number, from = new Date()): string {
  const date = new Date(Date.UTC(from.getUTCFullYear(), from.getUTCMonth() - months, from.getUTCDate()));
  return date.toISOString().slice(0, 10);
}
/** The day an `until` stands for when it is shown: the last full day for "latest", else the date. */
export const untilDay = (data: {until?: string}): string | undefined => data.until === "latest" ? lastFullDay() : data.until;
const monthYear = (iso: string) => new Date(iso + "T00:00:00Z").toLocaleDateString(intlLocale(), { timeZone: "UTC", month: "short", year: "numeric" });
/** "Jan 2016 – latest": the period of a data setting for the head of a page. */
export const periodText = (since: string, until: string) => `${monthYear(since)} – ${until === "latest" ? t("latest") : monthYear(until)}`;
/** "2Y", "6M" or the dates, for a since–until range ending today or yesterday. */
export function rangeLabel(since: string, until: string, now = new Date()): string {
  if (until === "latest") {
    for (const [months, label] of [[6, "6M"], [12, "1Y"], [24, "2Y"], [60, "5Y"], [120, "10Y"]] as const) if (since === monthsBack(months, now)) return label;
    return t("{since} – latest", {since});
  }
  const end = Date.parse(until + "T00:00:00Z"), last = Date.parse(now.toISOString().slice(0, 10) + "T00:00:00Z");
  if (last - end <= DAY) for (const [months, label] of [[6, "6M"], [12, "1Y"], [24, "2Y"], [60, "5Y"], [120, "10Y"]] as const) if (since === monthsBack(months, now)) return label;
  return `${since} – ${until}`;
}
/** A historical index the way runs name it: the index's name and that its members follow their effective dates. */
export const indexText = (name: string) => t("{name} members", {name});
/** What the symbols are: the symbols themselves, the research list's name, the historical index or the code's rule; null when nothing is chosen. */
export function universeText(data: DataSettings, lists: ResearchListSummary[] | null, indexes: IndexMaterial[] | null = null): string | null {
  const symbols = data.symbols ?? [];
  if (symbols.length) {
    return symbols.length > 2
      ? `${symbolEntryDisplay(symbols[0])} +${symbols.length - 1}`
      : symbols.map(symbolEntryDisplay).join(", ");
  }
  const listId = data.list ?? data.listId;
  if (listId) {
    const found = lists === null ? undefined : lists.find(item => item.id === listId);
    return found === undefined ? t("Research list") : `${found.name} (${found.count})`;
  }
  if (data.index) {
    const selected = data.index;
    const found = indexes === null ? undefined : indexes.find(item => item.index.instrumentId === selected.instrument.instrumentId);
    const instrument = found === undefined ? selected.instrument : found.index;
    return indexText(instrument.name ?? instrument.displaySymbol);
  }
  return data.universe === "code" ? t("Rule in the code") : null;
}
/** Whether a run has what it needs: the symbols chosen one way, a bar period and a range. */
export const dataReady = (data: DataSettings) => universeText(data, null) !== null && Boolean(data.timeframe && data.since && data.until);
export function dataSummary(data: DataSettings, lists: ResearchListSummary[] | null = null, indexes: IndexMaterial[] | null = null): string | null {
  const universe = universeText(data, lists, indexes);
  if (universe === null || !data.timeframe || !data.since || !data.until) return null;
  const often = data.timeframe === "1d" ? t("each day") : data.timeframe;
  const range = data.until === "latest" ? rangeLabel(data.since, data.until) : `${monthYear(data.since)} – ${monthYear(data.until)}`;
  return `${universe} ${often} · ${range}`;
}

/** Calls `callback` with each event of `name` while mounted; the latest callback is used without resubscribing.
    `onReconnect` reads everything again once Quant restarted (events sent meanwhile are not delivered). */
export function useEvent(ctx: ModuleContext, name: string, callback: (payload: Json) => void, onReconnect?: () => void) {
  const latest = useRef(callback);
  const reconnected = useRef(onReconnect);
  latest.current = callback;
  reconnected.current = onReconnect;
  useEffect(() => {
    const held = holdSubscriptions();
    held.keep(ctx.events.subscribe(name, payload => {if (held.live()) latest.current(payload);},
      {onReopen: () => {if (held.live()) reconnected.current?.();}}));
    return held.close;
  }, [ctx, name]);
}

/** A failure that only says the panel's module scope is gone (the panel closed or switched): nothing is left to tell. Others are thrown on. */
export function unlessUnloaded(error: unknown): void {
  if ((error as {code?: string} | null)?.code !== "provider_unloaded") throw error;
}

/** The subscriptions a mounted page holds. `close` ends them; one that arrives after it is closed at once. */
export function holdSubscriptions() {
  let live = true;
  const subscriptions: {close(): Promise<void>}[] = [];
  const end = (subscription: {close(): Promise<void>}) => void subscription.close().catch(unlessUnloaded);
  return {
    live: () => live,
    keep(pending: Promise<{close(): Promise<void>}>) {
      void pending.then(subscription => {if (live) subscriptions.push(subscription); else end(subscription);}).catch(unlessUnloaded);
    },
    close() {live = false; subscriptions.splice(0).forEach(end);},
  };
}

/** How often a page reads again at most when events come in: a run reports several times a second, the page follows once a second. */
export const EVENT_READ_EVERY = 1000;

/** `fn` at most once per `every` ms: a call after a quiet spell runs at once, calls inside the window fold into one at its end, so the last change always shows. */
export function throttle(fn: () => void, every = EVENT_READ_EVERY): {(): void; cancel(): void} {
  let last = -Infinity;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const run = () => {timer = null; last = Date.now(); fn();};
  const call = () => {
    if (timer !== null) return;
    const wait = last + every - Date.now();
    if (wait <= 0) run();
    else timer = setTimeout(run, wait);
  };
  return Object.assign(call, {cancel: () => {if (timer !== null) clearTimeout(timer); timer = null;}});
}

/** `throttle` for a component: the latest `fn` is used, a pending call is dropped on unmount. */
export function useThrottled(fn: () => void, every = EVENT_READ_EVERY) {
  const latest = useRef(fn);
  latest.current = fn;
  const throttled = useRef<ReturnType<typeof throttle> | null>(null);
  throttled.current ??= throttle(() => latest.current(), every);
  useEffect(() => () => throttled.current?.cancel(), []);
  return throttled.current;
}

const moment = (value: number) => new Date(value).toISOString().slice(0, 16).replace("T", " ");
/** An error detail value in words: millisecond times as UTC dates, ranges as "from – to", lists one after another. */
export function detailText(value: unknown): string {
  if (typeof value === "number") return value > 1e11 ? moment(value) : plain(value);
  if (Array.isArray(value)) return value.map(detailText).join(", ");
  if (value !== null && typeof value === "object") {
    const record = value as Record<string, unknown>;
    for (const [low, high] of [["start", "end"], ["from", "to"]]) if (low in record && high in record) return `${detailText(record[low])} – ${detailText(record[high])}`;
    return Object.entries(record).map(([key, item]) => `${key} ${detailText(item)}`).join(", ");
  }
  return String(value);
}
