import spec from "../../native/allocation_capabilities.json";
import { allPages } from "../shared/pages";
/* Slimmed Allocation API adapter over Quant's 25 public actions + uncompacted UI run routes.
   Zero legacy held-out, trial, pin-review, or duplicate allocation routes. */
import { t } from "../i18n";
import type { ModuleContext } from "@talyx/sdk";
import { createClient as createQuantClient, type Axis } from "../../public/ts/types";
import { at, route } from "../types";
import { formatSweepCellSummary, normalizeDataSettings, type DataSettings, type ObjectDetail, type Parameter, type ParameterError, type RunState } from "../objects";
import type { PlotFigure } from "../chart/Plot";
import { waitQuantTask, cancelQuantTask, type TaskProgress } from "../shared/tasks";

export type AllocationMode = "standard" | "code";

export interface MethodCapability {
  assetBounds: boolean;
  groupBounds: boolean;
  net: boolean;
  covariance: boolean;
  budget: boolean;
  confidence: boolean;
  convex: boolean;
  costAware: boolean;
  homogeneous: boolean;
  maxTurnover: boolean;
  maxTurnoverRequiresNonZeroNet: boolean;
  measure: boolean;
  minReturn: boolean;
  regularization: boolean;
  returns: boolean;
  riskAversion: boolean;
  riskCaps: string[];
  short: boolean;
  tier: "primary" | "advanced";
  tracking: boolean;
  tree: boolean;
}

export const DEFAULT_CAPABILITIES = spec.methods as Record<string, MethodCapability>;
export const DEFAULTS = spec.defaults;

export interface AllocationOptions {
  mode: AllocationMode;
  capabilities: Record<string, MethodCapability>;
  primaryObjectives: string[];
  advancedObjectives: string[];
  covariances: string[];
  frequencies: string[];
  parameters: Parameter[];
  codeErrors: ParameterError[];
}

export interface PoolRow {
  ticker: string;
  name?: string;
  instrumentId?: string | null;
  group: string;
  currency?: string;
  from?: string;
  kind?: "strategy_returns" | "workspace_strategy" | "";
  versionId?: string;
  version?: number;
  strategyObjectId?: string;
  resolvedRunId?: string | null;
  resolvedRunNumber?: number | null;
  calendarId?: string;
  netOfCost?: boolean;
}

export interface WorkspaceStrategyCandidate {
  objectId: string;
  name: string;
  runId: string | null;
  runNumber: number | null;
  runState: string | null;
  currency?: string;
}

export interface CostRow {
  group: string;
  bps: number;
}

export interface GroupLimitRow {
  group: string;
  min: string;
  max: string;
}

export interface BudgetRow {
  group: string;
  share: number | string;
}

export interface AllocationMetrics {
  total?: number | null;
  cagr: number | null;
  vol: number | null;
  sharpe: number | null;
  maxDrawdown: number | null;
  turnover: number | null;
  costDrag?: number | null;
  cashWeight?: number | null;
  cashRateBasis?: string | null;
  vsBenchmark?: number | null;
  vsEqualWeight?: number | null;
  benchmarkLabel?: string | null;
  benchmarkIsEqual?: boolean;
  covarianceFrequency?: string;
  covarianceSampleObs?: number;
  unionAnnualization?: number;
  cells?: number;
  completed?: number;
  bestSharpe?: number | null;
  bestCagr?: number | null;
  bestCell?: number | null;
}

export interface LookaheadBadge {
  status: string;
  checkedAt?: number;
  maxDiff?: number;
  description?: string;
}

export interface AllocationRunRow {
  id: string;
  number: number;
  runKind: "single" | "sweep";
  state: RunState | "queued";
  stage?: string | null;
  createdAt: number;
  endedAt: number | null;
  metrics: AllocationMetrics | null;
  starred: boolean;
  note: string;
  lookaheadBadge: LookaheadBadge | null;
  publishedVersions: { itemId?: string; versionId?: string; version?: number }[];
  message: string | null;
  selectedCell?: number | null;
}

export interface AllocationWarning {
  kind?: string;
  asset?: string;
  date?: string;
  reason?: string;
  message: string;
}

export interface AllocationSymbolsSummary {
  requested: number;
  used: number;
  usedNames?: string[];
  dropped: { asset?: string; reason?: string; message?: string }[];
  skipped?: number;
  covarianceFrequency?: string;
  covarianceSampleObs?: number;
  crossTimezone?: boolean;
  unionAnnualization?: number;
}

export interface AllocationRunSummary extends AllocationRunRow {
  objectId: string;
  freezeId: string | null;
  resolvedUntil: string | null;
  symbols: AllocationSymbolsSummary | null;
  warnings: AllocationWarning[];
  cell?: number | null;
  cellLabel?: string | null;
  reportBuilt?: boolean;
  projectDigest?: string | null;
  settings: {
    mode?: AllocationMode;
    data?: DataSettings;
    params?: Record<string, unknown>;
    axes?: Axis[];
  };
}

export interface ThisPeriodRow {
  asset: string;
  label?: string;
  group: string | null;
  weight: number;
  riskShare: number;
  bound?: string | null;
  drifted?: number | null;
}

export interface PeriodTableRow {
  date: string;
  decisionDate?: string;
  plannedTurnover?: number;
  turnoverReason?: "initial" | "locked" | "drift";
  plannedCost?: number;
  initial?: boolean;
  buys?: number;
  sales?: number;
  covFreq?: string;
  covSampleObs?: number;
  locked?: string[];
  traded: boolean;
  turnover: number;
  cost: number;
  limits: string;
  status: string;
  note: string;
  fix?: string | null;
  deferralNotice?: string;
}

export interface DailyPoint {
  date: string;
  net: number;
  gross: number;
  cost: number;
  equity: number;
  benchmark?: number | null;
}

export interface BrinsonSection {
  outOfPool: boolean;
  netOfCost: boolean;
  includesDayZero?: boolean;
  rows: { group: string; allocation: number; selection: number; interaction: number; total: number }[];
  assetContributions?: Record<string, number>;
  groupContributions?: Record<string, number>;
  total: {
    allocation: number | null;
    selection: number | null;
    interaction: number | null;
    costDrag: number;
    grossReturn?: number;
    netReturn: number;
    benchmarkReturn: number;
    excess: number;
    closureError?: number;
  };
}

export interface StyleExposureRow {
  style: string;
  average: number | null;
  now: number | null;
  contribution: number | null;
}

export interface ShockScenarioRow {
  target?: string;
  targetKind?: "asset" | "group";
  targetKey?: string;
  shockPct?: number;
  scenario: string;
  kind: string;
  portfolio: number;
  worst: string;
}

export interface CostSensitivityCase {
  multiple: number;
  costMultiple?: number;
  label: string;
  cagr: number | null;
  sharpe: number | null;
  maxDrawdown: number | null;
  totalReturn?: number | null;
}

export interface AllocationSections {
  summary?: {
    metrics?: AllocationMetrics;
    covarianceFrequency?: string;
    covarianceSampleObs?: number;
    unionAnnualization?: number;
    crossTimezone?: boolean;
    warnings?: (string | AllocationWarning)[];
  };
  weights?: {
    thisPeriod: ThisPeriodRow[];
    periods: PeriodTableRow[];
    periodDates: string[];
    weights: Record<string, Record<string, number>>;
    riskShares: Record<string, Record<string, number>>;
    drifted?: Record<string, Record<string, number>>;
  };
  risk?: {
    measures: { label: string; value: number; plain?: boolean }[];
    scenarios: ShockScenarioRow[];
  };
  style?: {
    version: string;
    rows: StyleExposureRow[];
    groups: BrinsonSection | null;
    benchmarkLabel?: string;
  };
  brinson?: BrinsonSection | null;
  settings?: { settings: Record<string, unknown> };
  sweep?: SweepSectionData;
}

export interface SweepCellRow {
  cell: number;
  row: number;
  col: number;
  state: "completed" | "failed";
  cagr?: number | null;
  sharpe?: number | null;
  vol?: number | null;
  maxDrawdown?: number | null;
  turnover?: number | null;
  weightsMove?: number | null;
  error?: string;
  [axisName: string]: unknown;
}

export interface SweepSectionData {
  axes: string[];
  cells: SweepCellRow[];
}

export interface AllocationResultsBundle {
  runId: string;
  sections: AllocationSections;
  inputSettings: AllocationRunSummary["settings"];
  metrics: AllocationMetrics;
  currentWeights: Record<string, number> | null;
  scenarios: ShockScenarioRow[];
  lookaheadBadge: LookaheadBadge | null;
  work: {
    metrics: AllocationMetrics;
    currentWeights: Record<string, number> | null;
    warnings: AllocationWarning[];
    symbols: AllocationSymbolsSummary | null;
    daily: DailyPoint[];
  } | null;
}

export interface StrategyLibraryCandidate {
  itemId: string;
  name: string;
  versionId: string;
  version: number;
  currency: string;
  calendarId: string;
  netOfCost: boolean;
  publishedAt: number;
}

export type AllocationTabId = "summary" | "weights" | "risk" | "attribution" | "costs" | "settings";

export const ACTIVE = ["queued", "preparing", "running", "cancel_requested"];
export const isActive = (run: { state: string } | null | undefined) => Boolean(run && ACTIVE.includes(run.state));
export const usable = (run: AllocationRunRow | null | undefined) => Boolean(run && run.state === "completed");

export function isAllocationLookaheadLeak(badge: { status?: string } | null | undefined): boolean {
  return badge?.status === "leak_detected" || badge?.status === "mismatch";
}

export function lookaheadBadgeText(badge: LookaheadBadge | null | undefined): string {
  if (!badge?.status) return "";
  if (badge.status === "clean") return t("Code lookahead: clean");
  if (isAllocationLookaheadLeak(badge)) return t("Code lookahead: mismatch detected");
  if (badge.status === "inconclusive") return t("Code lookahead: inconclusive");
  return t("Code lookahead: {status}", { status: badge.status });
}

function toNum(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function normalizeMetrics(raw: Record<string, unknown> | null | undefined): AllocationMetrics | null {
  if (!raw || typeof raw !== "object") return null;
  return {
    total: toNum(raw.total),
    cagr: toNum(raw.cagr),
    vol: toNum(raw.vol),
    sharpe: toNum(raw.sharpe),
    maxDrawdown: toNum(raw.maxDrawdown),
    turnover: toNum(raw.turnover),
    costDrag: toNum(raw.costDrag),
    cashWeight: toNum(raw.cashWeight),
    cashRateBasis: typeof raw.cashRateBasis === "string" ? raw.cashRateBasis : null,
    vsBenchmark: toNum(raw.vsBenchmark),
    vsEqualWeight: toNum(raw.vsEqualWeight),
    benchmarkLabel: typeof raw.benchmarkLabel === "string" ? raw.benchmarkLabel : null,
    benchmarkIsEqual: typeof raw.benchmarkIsEqual === "boolean" ? raw.benchmarkIsEqual : undefined,
    covarianceFrequency: typeof raw.covarianceFrequency === "string" ? raw.covarianceFrequency : undefined,
    covarianceSampleObs: typeof raw.covarianceSampleObs === "number" ? raw.covarianceSampleObs : undefined,
    unionAnnualization: typeof raw.unionAnnualization === "number" ? raw.unionAnnualization : undefined,
    cells: typeof raw.cells === "number" ? raw.cells : undefined,
    completed: typeof raw.completed === "number" ? raw.completed : undefined,
    bestSharpe: toNum(raw.bestSharpe),
    bestCagr: toNum(raw.bestCagr),
    bestCell: typeof raw.bestCell === "number" ? raw.bestCell : null,
  };
}

function normalizeWarnings(raw: unknown): AllocationWarning[] {
  if (!Array.isArray(raw)) return [];
  return raw.map(item => {
    if (typeof item === "string") return { message: item };
    if (item && typeof item === "object") {
      const rec = item as Record<string, unknown>;
      return {
        kind: typeof rec.kind === "string" ? rec.kind : undefined,
        date: typeof rec.date === "string" ? rec.date : undefined,
        reason: typeof rec.reason === "string" ? rec.reason : undefined,
        asset: typeof rec.asset === "string" ? rec.asset : undefined,
        message: String(rec.message ?? rec.note ?? JSON.stringify(rec)),
      };
    }
    return { message: String(item) };
  });
}

export function normalizeAllocationRunRow(raw: Record<string, unknown>): AllocationRunRow {
  const nums = (raw.numbers ?? raw.metrics ?? null) as Record<string, unknown> | null;
  const errObj = raw.error as Record<string, unknown> | null | undefined;
  const msg = typeof raw.message === "string" && raw.message
    ? raw.message
    : errObj && typeof errObj === "object" && typeof errObj.message === "string"
      ? errObj.message
      : null;
  return {
    id: String(raw.runId ?? raw.id ?? ""),
    number: typeof raw.number === "number" ? raw.number : 0,
    runKind: raw.runKind === "sweep" ? "sweep" : "single",
    state: (raw.state ?? "completed") as AllocationRunRow["state"],
    stage: typeof raw.stage === "string" ? raw.stage : null,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : 0,
    endedAt: typeof raw.endedAt === "number" ? raw.endedAt : null,
    metrics: normalizeMetrics(nums),
    starred: Boolean(raw.starred),
    note: typeof raw.note === "string" ? raw.note : "",
    lookaheadBadge: (raw.lookaheadBadge && typeof raw.lookaheadBadge === "object" ? raw.lookaheadBadge : null) as LookaheadBadge | null,
    publishedVersions: Array.isArray(raw.publishedVersions) ? (raw.publishedVersions as AllocationRunRow["publishedVersions"]) : [],
    message: msg,
    selectedCell: typeof raw.selectedCell === "number" ? raw.selectedCell : null,
  };
}

export function normalizeAllocationRunSummary(raw: Record<string, unknown>): AllocationRunSummary {
  const row = normalizeAllocationRunRow(raw);
  const rawSettings = (raw.settings && typeof raw.settings === "object" ? raw.settings : {}) as AllocationRunSummary["settings"];
  const settings: AllocationRunSummary["settings"] = rawSettings.data
    ? { ...rawSettings, data: normalizeDataSettings(rawSettings.data) }
    : rawSettings;
  return {
    ...row,
    objectId: String(raw.objectId ?? ""),
    freezeId: typeof raw.freezeId === "string" ? raw.freezeId : null,
    resolvedUntil: typeof raw.resolvedUntil === "string" ? raw.resolvedUntil : null,
    symbols: (raw.symbols && typeof raw.symbols === "object" ? raw.symbols : null) as AllocationSymbolsSummary | null,
    warnings: normalizeWarnings(raw.warnings),
    cell: typeof raw.cell === "number" ? raw.cell : null,
    cellLabel: typeof raw.cell === "number" ? formatSweepCellSummary(raw) : null,
    reportBuilt: typeof raw.reportBuilt === "boolean" ? raw.reportBuilt : undefined,
    projectDigest: typeof raw.projectDigest === "string" ? raw.projectDigest : typeof raw.codeDigest === "string" ? raw.codeDigest : null,
    settings,
  };
}

// ---------------------------------------------------------------- Solid-surface Plot figure builders
export function buildPortfolioEquityFigure(
  daily: DailyPoint[] | undefined,
  compareDaily?: DailyPoint[] | null,
  compareNumber?: number,
  benchmarkLabel?: string | null,
): PlotFigure | null {
  if (!daily || daily.length < 2) return null;
  const dates = daily.map(pt => pt.date);
  const equity = daily.map(pt => pt.equity);
  let peak = 1;
  const drawdown = equity.map(val => {
    if (val > peak) peak = val;
    return peak > 0 ? ((val / peak) - 1) * 100 : 0;
  });
  const traces: Record<string, unknown>[] = [
    {
      type: "scatter",
      mode: "lines",
      name: t("Allocation"),
      x: dates,
      y: equity,
      xaxis: "x",
      yaxis: "y",
      meta: { role: "main", key: "alloc_eq" },
      line: { width: 1.9 },
    },
    {
      type: "scatter",
      mode: "lines",
      fill: "tozeroy",
      name: t("Drawdown"),
      x: dates,
      y: drawdown,
      xaxis: "x",
      yaxis: "y2",
      meta: { role: "drawdown", key: "alloc_dd" },
      line: { width: 1.1 },
    },
  ];
  if (daily.some(row => row.benchmark != null)) {
    traces.push({ type: "scatter", mode: "lines", name: benchmarkLabel || t("Benchmark"),
      x: dates, y: daily.map(row => row.benchmark), meta: { role: "benchmark", key: "benchmark" } });
  }
  if (compareDaily && compareDaily.length >= 2) {
    traces.push({
      type: "scatter",
      mode: "lines",
      name: `#${compareNumber ?? ""}`,
      x: compareDaily.map(pt => pt.date),
      y: compareDaily.map(pt => pt.equity),
      xaxis: "x",
      yaxis: "y",
      meta: { role: "compare", key: "compare_eq" },
      line: { width: 1.3, dash: "dash" },
    });
  }
  return {
    data: traces,
    layout: {
      xaxis: { type: "date", anchor: "y2" },
      yaxis: { domain: [0.3, 1], tickformat: ".2f" },
      yaxis2: { domain: [0, 0.24], ticksuffix: "%" },
      meta: { key: "alloc-equity" },
    },
  };
}

export function assetLabel(pool: PoolRow[], asset: string): string {
  const row = pool.find(item => (item.versionId ?? item.strategyObjectId ?? item.ticker) === asset || item.ticker === asset);
  if (!row) return asset;
  if (row.versionId) {
    return [row.name || row.ticker, row.version ? `v${row.version}` : ""].filter(Boolean).join(" ");
  }
  if (row.strategyObjectId) {
    return row.name || row.ticker || asset;
  }
  return asset;
}

export function cashRateLabel(basis: string | null | undefined): string {
  if (!basis || basis === "zero") return t("0% cash rate");
  if (basis === "irx" || basis === "tbill") return t("T-bill (^IRX)");
  if (basis === "fixed") return t("Fixed rate");
  return basis;
}

const GROUP_DISPLAY: Record<string, string> = {
  Stocks: t("Stocks"),
  Funds: t("Funds"),
  Bonds: t("Bonds"),
  Crypto: t("Crypto"),
  Commodities: t("Commodities"),
  Currencies: t("Currencies"),
  Indices: t("Indices"),
  Cash: t("Cash"),
  "Uninvested cash": t("Uninvested cash"),
  Other: t("Other"),
  Strategies: t("Strategies"),
};

export const groupDisplay = (name: string) => Object.hasOwn(GROUP_DISPLAY, name) ? GROUP_DISPLAY[name] : name;

const COVARIANCE_PERIODS: Record<string, string> = {
  daily: t("Daily returns"),
  weekly: t("Weekly (W-FRI)"),
  monthly: t("Monthly returns"),
};

export function covariancePeriod(value?: string): string {
  return value && Object.hasOwn(COVARIANCE_PERIODS, value) ? COVARIANCE_PERIODS[value] : "—";
}

const EXCLUSION_REASONS: Record<string, string> = {
  zero_variance: t("no variation in returns"),
  missing_data: t("incomplete returns"),
  no_data: t("no price data"),
  stale: t("stale prices"),
  delisted: t("delisted"),
  outside_pool: t("outside the eligible pool"),
  halted: t("trading halted"),
};

/** Prefer a dated exclusion over its summary. The same asset can have several distinct warnings. */
export function allocationNotices(
  pool: PoolRow[], dropped: AllocationSymbolsSummary["dropped"], warnings: AllocationWarning[],
): AllocationWarning[] {
  const notices = warnings.map(w => {
    if (!w.asset) return w;
    const asset = assetLabel(pool, w.asset);
    const message = w.date && w.reason && EXCLUSION_REASONS[w.reason]
      ? t("{asset} excluded on {date} ({reason}).", { asset, date: w.date, reason: EXCLUSION_REASONS[w.reason] })
      : w.message.replace(w.asset, () => asset);
    return { ...w, message };
  });
  for (const d of dropped) {
    if (d.reason && warnings.some(w => w.asset === d.asset && w.reason === d.reason)) continue;
    const reason = (d.reason && EXCLUSION_REASONS[d.reason]) || d.message || t("insufficient data");
    notices.push({ ...d, message: t("Excluded {asset}: {reason}", { asset: assetLabel(pool, d.asset ?? "?"), reason }) });
  }
  return notices;
}

export function flatWeightLabel(figure: PlotFigure | null): string | null {
  if (figure?.data?.length !== 1) return null;
  const trace = figure.data[0] as {name: string; y: number[]};
  return trace.y.length && trace.y.every(value => Math.abs(value - 100) < 1e-8) ? trace.name : null;
}

export function buildWeightEvolutionFigure(
  weightsByDate: Record<string, Record<string, number>> | undefined,
  pool: PoolRow[],
  by: "group" | "asset",
  keyPrefix = "weights",
): PlotFigure | null {
  if (!weightsByDate) return null;
  const dates = Object.keys(weightsByDate).sort();
  if (!dates.length) return null;
  const groupOf = new Map(pool.map(r => [r.versionId ?? r.strategyObjectId ?? r.ticker, r.group || "Other"]));
  const allAssets = Array.from(new Set(dates.flatMap(d => Object.keys(weightsByDate[d] ?? {}))));
  const seriesNames = by === "group"
    ? Array.from(new Set(allAssets.map(a => groupOf.get(a) ?? "Other")))
    : allAssets;
  if (!seriesNames.length) return null;

  const traces = seriesNames.map((name, idx) => {
    const ys = dates.map(d => {
      const row = weightsByDate[d] ?? {};
      if (by === "asset") return (row[name] ?? 0) * 100;
      let sum = 0;
      for (const [asset, w] of Object.entries(row)) {
        if ((groupOf.get(asset) ?? "Other") === name) sum += w;
      }
      return sum * 100;
    });
    return {
      type: "scatter",
      mode: "lines",
      stackgroup: "one",
      name: by === "asset" ? assetLabel(pool, name) : groupDisplay(name),
      x: dates,
      y: ys,
      meta: { role: "part", index: idx, key: `${keyPrefix}:${name}` },
      line: { width: 1.2 },
    };
  });

  if (keyPrefix === "weights") {
    const allNonNegative = dates.every(d => Object.values(weightsByDate[d] ?? {}).every(w => w >= -1e-6));
    if (allNonNegative) {
      const cashYs = dates.map(d => {
        const sum = Object.values(weightsByDate[d] ?? {}).reduce((acc, w) => acc + w, 0);
        return Math.max(0, 1 - sum) * 100;
      });
      if (cashYs.some(v => v > 0.5)) {
        traces.push({
          type: "scatter",
          mode: "lines",
          stackgroup: "one",
          name: groupDisplay("Uninvested cash"),
          x: dates,
          y: cashYs,
          meta: { role: "part", index: traces.length, key: `${keyPrefix}:__cash__` },
          line: { width: 1.2 },
        });
      }
    }
  }

  return {
    data: traces,
    layout: {
      xaxis: { type: "date" },
      yaxis: { ticksuffix: "%" },
      meta: { key: `alloc-${keyPrefix}-${by}` },
    },
  };
}

export function buildTurnoverFigure(periods: PeriodTableRow[] | undefined): PlotFigure | null {
  if (!periods || !periods.length) return null;
  const ordered = [...periods].reverse();
  return {
    data: [
      {
        type: "bar",
        name: t("Turnover"),
        x: ordered.map(p => p.date),
        y: ordered.map(p => p.turnover * 100),
        meta: { role: "main", key: "alloc_to" },
      },
    ],
    layout: {
      xaxis: { type: "date" },
      yaxis: { ticksuffix: "%" },
      meta: { key: "alloc-turnover" },
    },
  };
}

export function extractAllocationMode(detail: ObjectDetail): AllocationMode {
  const raw = detail.mode ?? (detail.settings as Record<string, unknown>).mode;
  return raw === "code" ? "code" : "standard";
}

// ---------------------------------------------------------------- Allocation API client
export const allocationApi = (ctx: ModuleContext) => {
  const quant = createQuantClient(ctx);

  return {
    readOptions: async (objectId: string): Promise<AllocationOptions> => {
      const res = (await quant.read_object({ objectId, part: "options" })) as Record<string, unknown>;
      return {
        mode: res.mode === "code" ? "code" : "standard",
        capabilities: res.capabilities as Record<string, MethodCapability>,
        primaryObjectives: res.primaryObjectives as string[],
        advancedObjectives: res.advancedObjectives as string[],
        covariances: res.covariances as string[],
        frequencies: res.frequencies as string[],
        parameters: Array.isArray(res.parameters) ? (res.parameters as Parameter[]) : [],
        codeErrors: Array.isArray(res.codeErrors) ? (res.codeErrors as ParameterError[]) : [],
      };
    },

    listStrategySnapshots: async (): Promise<StrategyLibraryCandidate[]> => {
      const res = {items: await allPages(async cursor => {
        const page = await quant.read_library({kind: "strategy_returns", limit: 100, cursor});
        return {...page, items: page.items!};
      })};
      const out: StrategyLibraryCandidate[] = [];
      for (const item of res.items) {
        const itemId = String(item.itemId);
        const versions = Number(item.versionCount) > 1 ? await allPages(async cursor => {
          const page = await quant.read_library({itemId, part: "summary", cursor});
          return {...page, items: page.versions!};
        }) : [{...item, version: item.latestVersion, versionId: item.latestVersionId, createdAt: item.updatedAt}];
        for (const row of versions) {
          if (!row.currency || !row.calendarId || typeof row.netOfCost !== "boolean") {
            throw new Error(t("Strategy returns require currency, calendar and cost information."));
          }
          out.push({itemId, name: String(item.name), versionId: String(row.versionId), version: Number(row.version),
            currency: String(row.currency), calendarId: String(row.calendarId),
            netOfCost: row.netOfCost, publishedAt: Number(row.createdAt)});
        }
      }
      return out;
    },

    listWorkspaceStrategies: async (): Promise<WorkspaceStrategyCandidate[]> => {
      const items = await allPages(async cursor => {
        const page = await quant.list_objects({ scope: "workspace", kind: "strategy", limit: 200, cursor });
        return { items: page.items, nextCursor: page.nextCursor };
      });
      return items.map(item => {
        const raw = item as Record<string, unknown>;
        const rep = (raw.representativeRun ?? raw.latestRun ?? null) as Record<string, unknown> | null;
        return {
          objectId: String(raw.objectId ?? ""),
          name: String(raw.name ?? raw.objectId ?? ""),
          runId: rep ? String(rep.runId ?? rep.id ?? "") || null : null,
          runNumber: typeof rep?.number === "number" ? rep.number : null,
          runState: typeof rep?.state === "string" ? rep.state : null,
          currency: typeof rep?.currency === "string" ? rep.currency : undefined,
        };
      }).filter(item => Boolean(item.objectId));
    },

    runs: async (objectId: string): Promise<{ items: AllocationRunRow[]; total: number }> => {
      const items = await allPages(cursor => quant.list_runs({objectId, limit: 100, cursor, scope: "all"}));
      return {
        items: items.map(item => normalizeAllocationRunRow(item as Record<string, unknown>)),
        total: items.length,
      };
    },

    runSummary: async (runId: string, signal?: AbortSignal, cell?: number | null): Promise<AllocationRunSummary> => {
      const raw = await route<Record<string, unknown>>(
        ctx,
        "GET",
        at`/runs/${runId}`,
        { part: "summary", ...(cell != null ? { cell } : {}) },
        signal ? { signal } : undefined,
      );
      return normalizeAllocationRunSummary(raw);
    },

    results: async (runId: string, compareTo?: string, signal?: AbortSignal, cell?: number): Promise<AllocationResultsBundle> => {
      const raw = await route<{ data?: Record<string, unknown> }>(ctx, "GET", at`/runs/${runId}`, {
        part: "results",
        ...(cell != null ? {cell} : {}),
        ...(compareTo ? { compareTo } : {}),
      }, signal ? { signal } : undefined);
      const data = raw.data ?? {};
      const rawWork = (data.work && typeof data.work === "object" ? data.work : null) as Record<string, unknown> | null;
      const rawInput = (data.inputSettings && typeof data.inputSettings === "object" ? data.inputSettings : {}) as AllocationRunSummary["settings"];
      const inputSettings: AllocationRunSummary["settings"] = rawInput.data
        ? { ...rawInput, data: normalizeDataSettings(rawInput.data) }
        : rawInput;
      return {
        runId,
        inputSettings,
        sections: (data.sections && typeof data.sections === "object" ? data.sections : {}) as AllocationSections,
        metrics: normalizeMetrics((data.metrics ?? {}) as Record<string, unknown>) ?? { cagr: null, vol: null, sharpe: null, maxDrawdown: null, turnover: null },
        currentWeights: (data.currentWeights && typeof data.currentWeights === "object" ? data.currentWeights : null) as Record<string, number> | null,
        scenarios: Array.isArray(data.scenarios) ? (data.scenarios as ShockScenarioRow[]) : [],
        lookaheadBadge: (data.lookaheadBadge && typeof data.lookaheadBadge === "object" ? data.lookaheadBadge : null) as LookaheadBadge | null,
        work: rawWork
          ? {
              metrics: normalizeMetrics((rawWork.metrics ?? {}) as Record<string, unknown>) ?? { cagr: null, vol: null, sharpe: null, maxDrawdown: null, turnover: null },
              currentWeights: (rawWork.currentWeights && typeof rawWork.currentWeights === "object" ? rawWork.currentWeights : null) as Record<string, number> | null,
              warnings: normalizeWarnings(rawWork.warnings),
              symbols: (rawWork.symbols && typeof rawWork.symbols === "object" ? rawWork.symbols : null) as AllocationSymbolsSummary | null,
              daily: Array.isArray(rawWork.daily) ? (rawWork.daily as DailyPoint[]) : [],
            }
          : null,
      };
    },

    sweepData: async (runId: string, signal?: AbortSignal): Promise<SweepSectionData | null> => {
      const raw = await route<{ data?: SweepSectionData }>(ctx, "GET", at`/runs/${runId}`, { part: "sweep" }, signal ? { signal } : undefined);
      return raw.data ?? null;
    },

    selectSweepCell: (runId: string, cell: number | null) =>
      route<{ runId: string; selectedCell: number | null }>(ctx, "POST", at`/runs/${runId}/sweep/select`, { cell }),

    costSensitivity: async (runId: string, multiples: number[] = [0, 0.5, 1, 2, 3], cell?: number): Promise<CostSensitivityCase[]> => {
      const raw = await route<{ cases?: Record<string, unknown>[] }>(ctx, "GET", at`/runs/${runId}`, {
        part: "cost_sensitivity",
        ...(cell != null ? {cell} : {}),
        costMultiples: multiples.join(","),
      });
      if (!Array.isArray(raw.cases)) return [];
      return raw.cases.map(item => {
        const rawMult = item.costMultiple ?? item.multiple;
        const mult = typeof rawMult === "number" && Number.isFinite(rawMult) ? rawMult : Number(rawMult ?? 1);
        return {
          multiple: mult,
          costMultiple: mult,
          label: typeof item.label === "string" && item.label ? item.label : `${mult}×`,
          cagr: toNum(item.cagr),
          sharpe: toNum(item.sharpe),
          maxDrawdown: toNum(item.maxDrawdown),
          totalReturn: toNum(item.totalReturn),
        };
      });
    },

    shockPreview: async (runId: string, shockTarget: string, shockPct: number, cell?: number): Promise<ShockScenarioRow> => {
      const raw = await route<{ scenario: ShockScenarioRow }>(ctx, "GET", at`/runs/${runId}`, {
        part: "shock_preview",
        ...(cell != null ? {cell} : {}),
        shockTarget,
        shockPct,
      });
      return raw.scenario;
    },

    saveShock: async (runId: string, shockTarget: string, shockPct: number): Promise<{ scenario: ShockScenarioRow; scenarios: ShockScenarioRow[] }> => {
      const res = (await quant.manage_run({ op: "save_shock", runId, shockTarget, shockPct })) as Record<string, unknown>;
      return {
        scenario: res.scenario as ShockScenarioRow,
        scenarios: Array.isArray(res.scenarios) ? (res.scenarios as ShockScenarioRow[]) : [],
      };
    },

    startSingle: async (objectId: string, onProgress?: (progress: TaskProgress) => void) => {
      const ref = await quant.start_run({ mode: "single", objectId });
      return {
        taskId: ref.taskId,
        done: waitQuantTask<Record<string, unknown>>(ctx, ref, { onProgress }),
      };
    },

    startSweep: async (objectId: string, axes: [Axis, ...Axis[]], onProgress?: (progress: TaskProgress) => void) => {
      const ref = await quant.start_run({ mode: "sweep", objectId, axes });
      return {
        taskId: ref.taskId,
        done: waitQuantTask<Record<string, unknown>>(ctx, ref, { onProgress }),
      };
    },

    analyzeLookahead: async (runId: string, onProgress?: (progress: TaskProgress) => void) => {
      const ref = await quant.analyze_run({ runId, kind: "lookahead" });
      return waitQuantTask<Record<string, unknown>>(ctx, ref, { onProgress });
    },

    cancelRun: (runId: string) => quant.manage_run({ op: "cancel", runId }),
    cancelTask: (taskId: string) => cancelQuantTask(ctx, taskId),
    annotate: (runId: string, input: { starred?: boolean; note?: string }) => quant.manage_run({ op: "annotate", runId, ...input }),
    deleteRun: (runId: string) => quant.manage_run({ op: "delete", runId }),

    publishSnapshot: async (runId: string, name?: string, note?: string, cell?: number | null, onProgress?: (progress: TaskProgress) => void) => {
      const ref = await quant.publish_snapshot({
        source: "from_run",
        runId, ...(cell != null ? {cell} : {}),
        ...(name?.trim() ? { name: name.trim() } : {}),
        ...(note?.trim() ? { note: note.trim() } : {}),
      });
      return waitQuantTask<{ itemId: string; versionId: string; name: string; version: number; rowCount: number }>(ctx, ref, { onProgress });
    },
  };
};

export type AllocationApi = ReturnType<typeof allocationApi>;
