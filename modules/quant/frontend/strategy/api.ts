/* Strategy page API adapter over Quant's real 26 public actions + uncompacted UI projection routes. */
import { t } from "../i18n";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import type { AnalyzeRun, Axis } from "../../public/ts/types";
import { formatSweepCellSummary, normalizeDataSettings, type DataSettings, type ParamValue, type RunState } from "../objects";
import type { PlotFigure } from "../chart/Plot";
import { downsamplePairs } from "../chart/downsample";
import {
  ACTIVE_RUN_STATES,
  createRunLifecycleApi,
  isRunActive,
  normalizeCalcEpoch,
  toFiniteNumber,
  type TablePage,
} from "../shared/runApi";
import type { FundamentalsNotice } from "../shared/FundamentalsControls";
import type { TaskProgress } from "../shared/tasks";
import type { EventMode, HedgedMarginMode, IntrabarMode, PositionMode, StrategyCapabilities } from "./capabilities";

export type MarketKind = "perpetual" | "spot" | "stock" | "fx" | "cfd";

export interface ReportProjection {
  hasTax?: boolean;
  hasFunding?: boolean;
  hasSwap?: boolean;
  hasBorrow?: boolean;
  hasMargin?: boolean;
  hasSectors?: boolean;
  hasTPlusOne?: boolean;
  hasContractMultiplier?: boolean;
  fxNoOvernightSwap?: boolean;
  costRows?: string[];
  instrumentColumns?: string[];
}

export interface IntradayMetrics {
  peakDrawdown?: number | null;
  peakGrossExposure?: number | null;
  peakNetExposure?: number | null;
  peakMarginUsed?: number | null;
  peakMaintenanceMargin?: number | null;
  barCount?: number | null;
}

export function normalizeIntradayMetrics(raw: unknown): IntradayMetrics | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const peakDrawdown = toNum(r.peakDrawdown ?? r.maxDrawdown);
  const peakGrossExposure = toNum(r.peakGrossExposure);
  const peakNetExposure = toNum(r.peakNetExposure ?? r.peakNetExposureAbs);
  const peakMarginUsed = toNum(r.peakMarginUsed);
  const peakMaintenanceMargin = toNum(r.peakMaintenanceMargin ?? r.peakMaintMargin);
  const barCount = toNum(r.barCount);
  if (
    peakDrawdown === null
    && peakGrossExposure === null
    && peakNetExposure === null
    && peakMarginUsed === null
    && peakMaintenanceMargin === null
    && barCount === null
  ) {
    return null;
  }
  return {
    peakDrawdown,
    peakGrossExposure,
    peakNetExposure,
    peakMarginUsed,
    peakMaintenanceMargin,
    barCount,
  };
}

export interface RunSettings {
  capital: number;
  currency: string;
  maxPosition: number;
  reportCurrency?: string;
  exchange: {
    leverage: number;
    liquidation: boolean;
    maintenancePct: number;
    stopTrigger: "last" | "mark" | "index";
    shortMaintenancePct?: number;
  };
  limitThroughTicks: number;
  costs: {
    feePct?: number | null;
    makerPct?: number | null;
    commissionBps?: number | null;
    commissionPerLot?: number | null;
    marginInterestPct?: number;
    halfSpreadAbs?: number;
    slippageBps: number;
    halfSpreadBps: number;
    impact: number;
    volumeCapPct: number | null;
    funding?: boolean;
    swap?: boolean;
    borrowPct?: number;
  };
  fill: "nextOpen" | "nextClose";
  shorting: "allowed" | "off";
  eventMode?: EventMode;
  intrabar?: IntrabarMode;
  magnifierTimeframe?: string;
  tickKind?: "quotes" | "trades";
  positionMode?: PositionMode;
  hedgedMarginMode?: HedgedMarginMode;
  latencyMs?: number;
  throttleMs?: number;
  minPriceDelta?: number;
  minTradeSize?: number;
  benchmark: {kind: "hold" | "symbol" | "equal" | "none"; symbol?: string};
  riskFree: {basis: "irx" | "zero" | "fixed"; pct?: number};
}

export interface RunSettingsView {
  objectId: string;
  kind: MarketKind;
  effective: RunSettings;
  defaults: RunSettings;
  stored: Partial<RunSettings>;
  commission?: {perShare: number; minimum: number; maximumRate: number} | null;
  applicable: {exchange: string[]; benchmark: string[]; shorting: boolean; costs?: string[]; positionModes?: string[]};
  markets?: string[];
  currencies?: string[];
  isMultiMarket?: boolean;
  isMultiCurrency?: boolean;
  capabilities?: Record<string, unknown>;
  strategyCapabilities?: StrategyCapabilities | null;
  reportProjection?: ReportProjection;
  notes?: string[];
  alsoBuilt?: string;
}

export interface Stats {
  totalReturn: number | null;
  cagr: number | null;
  maxDrawdown: number | null;
  sharpe: number | null;
  overBenchmark: number | null;
  costsAYear: number | null;
  trades: number;
  rejected?: number;
  sortino: number | null;
  volatility: number | null;
  calmar: number | null;
  winRate: number | null;
  profitFactor: number | null;
  openAtEnd?: number;
  benchmarkCagr?: number | null;
}

export interface LookaheadBadge {
  status: "clean" | "leak_detected" | "mismatch" | "inconclusive";
  scope?: string;
  checkedAt?: number;
  cutBar?: number;
  description?: string;
  maxEquityDiff?: number;
}

export interface Failure {
  internalDetails?: Record<string, unknown>;
  file: string | null;
  line: number | null;
  error: string;
  stage: string;
  simulatedAt: number | null;
  instrument: string | null;
  cause: string;
  tradesBefore: number | null;
  equityBefore: number | null;
  function?: string | null;
  sourceLine?: string | null;
  locals: [string, string][];
  withoutPrice: string[] | null;
  inEngine: boolean;
  partial: boolean;
}

export interface StrategyRun {
  id: string;
  objectId: string;
  editableObjectId?: string | null;
  number: number;
  kind: "single" | "sweep" | "walk_forward" | "notebook_backtest";
  state: RunState | "queued";
  stage?: string | null;
  createdAt: number;
  endedAt: number | null;
  seconds: number | null;
  settings: {data: DataSettings; run: Partial<RunSettings>; params: Record<string, ParamValue>};
  stats: Stats | null;
  failure: Failure | null;
  starred: boolean;
  note: string;
  lookaheadBadge: LookaheadBadge | null;
  publishedVersions: {itemId?: string; versionId?: string; version?: number; name?: string}[];
  dataTo: string | null;
  message: string | null;
  selectedCell?: number | null;
  sweepSummary?: Record<string, unknown> | null;
  cell?: number | null;
  cellLabel?: string | null;
  reportBuilt?: boolean;
  engineBuildId?: string | null;
  projectDigest?: string | null;
  calcEpoch?: number | null;
  legacyCalc?: boolean;
}

export interface StrategyRunRow {
  id: string;
  number: number;
  kind: StrategyRun["kind"];
  state: StrategyRun["state"];
  stage?: string | null;
  createdAt: number;
  endedAt: number | null;
  stats: Stats | null;
  failure: {error: string | null; line: number | null} | null;
  starred: boolean;
  note: string;
  lookaheadBadge: LookaheadBadge | null;
  publishedVersions: {itemId?: string; versionId?: string; version?: number; name?: string}[];
  selectedCell?: number | null;
  windows?: number | null;
  sweepSummary?: {
    axes?: ({name: string; label?: string; values?: unknown[]} | string)[];
    totalCombos?: number;
    completedCount?: number;
    failedCount?: number;
    bestCell?: number | null;
    total?: number;
    completed?: number;
    failed?: number;
    windows?: number;
    metric?: string;
    best?: {metric?: string; value?: number; index?: number; params?: Record<string, unknown>} | null;
  } | null;
  message?: string | null;
  reportBuilt?: boolean;
  calcEpoch?: number | null;
  legacyCalc?: boolean;
}

export interface Trade {
  id: number;
  positionId?: string | null;
  entryTag?: string | null;
  instrument: string;
  instrumentId?: string;
  nativeInstrument: string;
  side: "Long" | "Short";
  entry: number;
  exit: number | null;
  entryPrice: number;
  exitPrice: number | null;
  exitBy: string;
  qty: number;
  pnl: number | null;
  ret: number | null;
  fees: number | null;
  spread: number | null;
  impact: number | null;
  funding: number | null;
  swap?: number | null;
  mae: number | null;
  mfe: number | null;
  bars: number | null;
  days: number | null;
}

export interface FillRow {
  fillId: string;
  orderId: string;
  instrument: string;
  instrumentId?: string | null;
  barIdx?: number | null;
  time: number | null;
  side: string;
  price: number | null;
  quantity: number | null;
  fee: number | null;
  tax?: number | null;
  spread: number | null;
  impact: number | null;
  tag: string | null;
  positionId?: string | null;
}

export interface LedgerRow {
  time: number | null;
  barIdx?: number | null;
  instrument: string | null;
  kind: string;
  amount: number | null;
  currency: string | null;
  rate: number | null;
  detail: string | null;
}

export interface LogLine {
  t: number;
  instrument: string | null;
  kind: string;
  text: string;
  trade?: number;
}

export interface Rebalance {
  at: number;
  targets: Record<string, number>;
  ranks?: Record<string, number>;
  values?: Record<string, number>;
  actual: Record<string, number>;
  count: number;
  unfilled: {name: string; reason: string}[];
  skipped: string | null;
  orders: {name: string; side: string; qty: number; filled: number; price: number | null; status: string; reason: string | null}[];
}

export interface Costs {
  fees: number;
  tax?: number;
  spread: number;
  impact: number;
  funding: number;
  swap?: number;
  borrow: number;
  total: number;
  gross: number;
  net: number;
  incomplete: {instrument: string; from: number; to: number; reason: string | null}[];
}

export interface ContributionRow {
  name: string;
  instrumentId?: string;
  nativeInstrument: string;
  sector: string | null;
  pnl: number | null;
  fees: number | null;
  costs?: number | null;
  gross: number | null;
  trades: number;
}

export interface StrategyWork {
  kind: "single" | "multi";
  currency: string;
  capital: number;
  annualization: number;
  benchmarkLabel: string;
  stats: Stats;
  span: [number, number] | null;
  tradesTotal: number;
  ordersTotal?: number;
  logTotal: number;
  rebalancesTotal?: number;
  costs: Costs;
  instrument: {id: string; symbol: string; type: string} | null;
  instruments?: {symbol: string; instrumentId: string; market?: string; assetClass?: string; currency?: string}[];
  instrumentCount: number;
  warnings: string[];
  assumptions?: Record<string, unknown> | null;
  engineBuildId?: string | null;
  reportProjection?: ReportProjection | null;
  intradayMetrics?: IntradayMetrics | null;
  barCount?: number | null;
  shortSample?: boolean;
  shortSampleNotice?: string | null;
  fundamentalsNotice?: FundamentalsNotice | null;
  equity?: [number, number][];
  drawdown?: [number, number][];
  benchmark?: [number, number][];
  userStats?: Record<string, number>;
  multi?: {
    rebalancesTotal: number;
    holdings: {name: string; instrumentId?: string; weight: number | null; pnl: number | null; days: number | null; sector: string | null}[];
    holdingsTotal: number;
    byInstrument: ContributionRow[];
  };
  figures?: {equity?: PlotFigure};
}

export type Figure = PlotFigure | {key: string; unavailable: string};

export interface ResultsViewData {
  runId: string;
  sections: Record<string, any>;
  missing: Record<string, string>;
  figuresFailed: Record<string, string>;
  toc: {id: string; title: string}[];
  lookaheadBadge?: LookaheadBadge | null;
  reportProjection?: ReportProjection | null;
  work?: StrategyWork | null;
  compared?: {runId: string; number: number; label: string; stats: Stats | null; rows?: Record<string, number | null>; against?: Record<string, number | null>; tradeStats?: Record<string, any>; whatDiffers?: string[]}[];
}

export interface MonteCarloResult {
  trades: number;
  simulations: number;
  seed: number;
  drawdown: {p50?: number; p75?: number; p90?: number; p95?: number; p99?: number; median?: number; worst?: number};
  topFiveShare: number | null;
  topFiveCount: number;
}

export interface ByYearResult {
  computed?: boolean;
  years?: {year: number; bars: number; warmupBars?: number; finalEquity: number; stats: Stats; costs?: Costs}[];
}

export interface CostSensitivityResult {
  computed?: boolean;
  costMultiples?: {costMultiple?: number; multiple?: number; label?: string; totalReturn?: number | null; cagr?: number | null; sharpe?: number | null; maxDrawdown?: number | null; stats?: Stats}[];
  capitals?: {capital: number; label?: string; totalReturn?: number | null; cagr?: number | null; sharpe?: number | null; maxDrawdown?: number | null; stats?: Stats}[];
}

export interface RunLaunchOverrides {
  autoFillTicks?: boolean;
  autoFillFinancials?: boolean;
  cacheOnly?: boolean;
  source?: string;
  depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
}

export interface VerifyOnTicksResult {
  computed?: boolean;
  verifyFreezeId?: string;
  tickKind: "quotes" | "trades";
  ticksProcessed: number;
  engineBuildId?: string | null;
  verifiedRange?: { start?: string | null; end?: string | null } | null;
  baselineMetrics: Record<string, number | null>;
  verifiedMetrics: Record<string, number | null>;
  deltas: Record<string, number>;
  costs?: Partial<Costs>;
  warnings?: (string | { message?: string })[];
  cell?: number | null;
}

export type Page<T> = TablePage<T>;

export const ACTIVE: readonly string[] = ACTIVE_RUN_STATES;
export const isActive = isRunActive;
export const usable = (run: StrategyRunRow | StrategyRun | null | undefined): boolean =>
  Boolean(
    run && run.state === "completed" && (
      run.kind === "single"
      || run.kind === "notebook_backtest"
      || (run.kind === "walk_forward" && run.reportBuilt !== false)
    ),
  );

function isMidnightUtc(ms: number): boolean {
  return ((ms % 86_400_000) + 86_400_000) % 86_400_000 === 0;
}

function formatEquityTimestamp(ms: number, intraday: boolean): string {
  const iso = new Date(ms).toISOString();
  return intraday ? iso : iso.slice(0, 10);
}

/** Build a solid-surface Plotly dual-subplot (equity + benchmark + underwater drawdown) figure from work arrays. */
export function buildEquityFigure(work: StrategyWork): PlotFigure | undefined {
  const eq = downsamplePairs(work.equity ?? [], 2000);
  if (eq.length < 2) return undefined;
  const bench = downsamplePairs(work.benchmark ?? [], 2000);
  const dd = downsamplePairs(work.drawdown ?? [], 2000);
  const hasIntraday = eq.some(([ms]) => !isMidnightUtc(ms))
    || bench.some(([ms]) => !isMidnightUtc(ms))
    || dd.some(([ms]) => !isMidnightUtc(ms));
  const xs = eq.map(([ms]) => formatEquityTimestamp(ms, hasIntraday));
  const ys = eq.map(([, val]) => val);
  const traces: Record<string, unknown>[] = [
    {
      type: "scatter",
      mode: "lines",
      name: t("Strategy"),
      x: xs,
      y: ys,
      xaxis: "x",
      yaxis: "y",
      meta: {role: "main"},
      line: {width: 1.8},
    },
  ];
  if (bench.length >= 2) {
    const rawBench = work.benchmarkLabel || t("Benchmark");
    const heldBench = /^(.+?) hold$/.exec(rawBench);
    const benchName = heldBench ? t("{name} hold", { name: heldBench[1] }) : rawBench;
    traces.push({
      type: "scatter",
      mode: "lines",
      name: benchName,
      x: bench.map(([ms]) => formatEquityTimestamp(ms, hasIntraday)),
      y: bench.map(([, val]) => val),
      xaxis: "x",
      yaxis: "y",
      meta: {role: "benchmark"},
      line: {width: 1.2, dash: "dash"},
    });
  }
  const hasDd = dd.length >= 2;
  if (hasDd) {
    traces.push({
      type: "scatter",
      mode: "lines",
      fill: "tozeroy",
      name: t("Drawdown"),
      x: dd.map(([ms]) => formatEquityTimestamp(ms, hasIntraday)),
      y: dd.map(([, val]) => val * 100),
      xaxis: "x",
      yaxis: "y2",
      meta: {role: "drawdown"},
      line: {width: 1.1},
    });
  }
  return {
    data: traces,
    layout: {
      margin: {l: 54, r: 16, t: 10, b: 28},
      showlegend: true,
      legend: {orientation: "h", x: 0, y: 1.04},
      xaxis: {type: "date", showgrid: true, anchor: hasDd ? "y2" : "y"},
      yaxis: hasDd ? {domain: [0.3, 1], title: work.currency || ""} : {title: work.currency || ""},
      ...(hasDd ? {yaxis2: {domain: [0, 0.24], ticksuffix: "%", title: t("DD")}} : {}),
    },
  };
}

const toNum = toFiniteNumber;

function normalizeStats(raw: Record<string, unknown> | null | undefined): Stats | null {
  if (!raw || typeof raw !== "object") return null;
  const trades = typeof raw.trades === "number" ? raw.trades : 0;
  const totalReturn = toNum(raw.totalReturn);
  const cagr = toNum(raw.cagr);
  const maxDrawdown = toNum(raw.maxDrawdown);
  const sharpe = toNum(raw.sharpe ?? raw.dailySharpe);
  if (totalReturn === null && cagr === null && sharpe === null && maxDrawdown === null && trades === 0) return null;
  return {
    totalReturn,
    cagr,
    maxDrawdown,
    sharpe,
    overBenchmark: toNum(raw.overBenchmark ?? raw.excessCagr),
    costsAYear: toNum(raw.costsAYear ?? raw.annualCosts),
    trades,
    rejected: typeof raw.rejected === "number" ? raw.rejected : undefined,
    sortino: toNum(raw.sortino),
    volatility: toNum(raw.volatility),
    calmar: toNum(raw.calmar),
    winRate: toNum(raw.winRate),
    profitFactor: toNum(raw.profitFactor),
    openAtEnd: typeof raw.openAtEnd === "number" ? raw.openAtEnd : undefined,
    benchmarkCagr: toNum(raw.benchmarkCagr),
  };
}

function normalizeFailure(raw: unknown): Failure | null {
  if (!raw || typeof raw !== "object") return null;
  const err = raw as Record<string, unknown>;
  const msg = String(err.message ?? err.error ?? "");
  if (!msg) return null;
  const line = typeof err.line === "number" ? err.line : null;
  const file = typeof err.file === "string" ? err.file : null;
  const cause = typeof err.traceback === "string" ? err.traceback : typeof err.cause === "string" ? err.cause : msg;
  const locals: [string, string][] = Array.isArray(err.locals) ? (err.locals as [string, string][]) : [];
  return {
    file,
    line,
    error: msg,
    stage: String(err.stage ?? "backtest"),
    simulatedAt: toNum(err.simulatedAt),
    instrument: typeof err.instrument === "string" ? err.instrument : null,
    cause,
    tradesBefore: toNum(err.tradesBefore),
    equityBefore: toNum(err.equityBefore),
    function: typeof err.function === "string" ? err.function : null,
    sourceLine: typeof err.sourceLine === "string" ? err.sourceLine : null,
    locals,
    withoutPrice: Array.isArray(err.withoutPrice) ? err.withoutPrice.map(String) : null,
    inEngine: line === null,
    partial: Boolean(err.partial),
  };
}

function normalizeKind(raw: unknown): StrategyRun["kind"] {
  const value = String(raw ?? "single");
  if (value === "sweep" || value === "walk_forward" || value === "notebook_backtest") return value;
  if (value === "walk") return "walk_forward";
  return "single";
}

export function normalizeRunRow(raw: Record<string, unknown>): StrategyRunRow {
  const nums = (raw.numbers ?? raw.metrics ?? null) as Record<string, unknown> | null;
  const errRaw = raw.error as Record<string, unknown> | null | undefined;
  const errorMsg = errRaw && typeof errRaw === "object" ? String(errRaw.message ?? errRaw.error ?? "") : typeof raw.message === "string" && raw.state === "failed" ? raw.message : null;
  const errorLine = errRaw && typeof errRaw === "object" && typeof errRaw.line === "number" ? errRaw.line : null;
  return {
    id: String(raw.runId ?? raw.id ?? ""),
    number: typeof raw.number === "number" ? raw.number : 0,
    kind: normalizeKind(raw.runKind ?? raw.kind),
    state: (raw.state ?? "completed") as StrategyRunRow["state"],
    stage: typeof raw.stage === "string" ? raw.stage : null,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : 0,
    endedAt: typeof raw.endedAt === "number" ? raw.endedAt : null,
    stats: normalizeStats(nums),
    failure: raw.state === "failed" ? {error: errorMsg, line: errorLine} : null,
    starred: Boolean(raw.starred),
    note: typeof raw.note === "string" ? raw.note : "",
    lookaheadBadge: (raw.lookaheadBadge && typeof raw.lookaheadBadge === "object" ? raw.lookaheadBadge : null) as LookaheadBadge | null,
    publishedVersions: Array.isArray(raw.publishedVersions) ? (raw.publishedVersions as StrategyRunRow["publishedVersions"]) : [],
    selectedCell: typeof raw.selectedCell === "number" ? raw.selectedCell : null,
    windows: toNum(nums?.windows),
    sweepSummary: (raw.sweepSummary && typeof raw.sweepSummary === "object" ? raw.sweepSummary : null) as StrategyRunRow["sweepSummary"],
    message: typeof raw.message === "string" ? raw.message : null,
    reportBuilt: typeof raw.reportBuilt === "boolean" ? raw.reportBuilt : undefined,
    ...normalizeCalcEpoch(raw),
  };
}

export function normalizeRunSummary(raw: Record<string, unknown>): StrategyRun {
  const row = normalizeRunRow(raw);
  const rawSettings = (raw.settings && typeof raw.settings === "object" ? raw.settings : {}) as Record<string, unknown>;
  const data = normalizeDataSettings(rawSettings.data);
  const run = (rawSettings.run && typeof rawSettings.run === "object" ? rawSettings.run : {}) as Partial<RunSettings>;
  const params = (rawSettings.params && typeof rawSettings.params === "object" ? rawSettings.params : {}) as Record<string, ParamValue>;
  const seconds = row.createdAt && row.endedAt ? Math.max(0, (row.endedAt - row.createdAt) / 1000) : null;
  return {
    id: row.id,
    objectId: String(raw.objectId ?? ""),
    editableObjectId: typeof raw.editableObjectId === "string" ? raw.editableObjectId : raw.editableObjectId === null ? null : undefined,
    number: row.number,
    kind: row.kind,
    state: row.state,
    stage: row.stage,
    createdAt: row.createdAt,
    endedAt: row.endedAt,
    seconds,
    settings: {data, run, params},
    stats: row.stats,
    failure: normalizeFailure(raw.error ?? (row.state === "failed" && raw.message ? {message: raw.message} : null)),
    starred: row.starred,
    note: row.note,
    lookaheadBadge: row.lookaheadBadge,
    publishedVersions: row.publishedVersions,
    dataTo: typeof raw.resolvedUntil === "string" ? raw.resolvedUntil : null,
    message: row.message ?? null,
    selectedCell: row.selectedCell ?? null,
    sweepSummary: (raw.sweepSummary ?? null) as Record<string, unknown> | null,
    cell: typeof raw.cell === "number" ? raw.cell : null,
    cellLabel: typeof raw.cell === "number" ? formatSweepCellSummary(raw) : null,
    reportBuilt: typeof raw.reportBuilt === "boolean" ? raw.reportBuilt : undefined,
    engineBuildId: typeof raw.engineBuildId === "string" ? raw.engineBuildId : null,
    projectDigest: typeof raw.projectDigest === "string" ? raw.projectDigest : typeof raw.codeDigest === "string" ? raw.codeDigest : null,
    calcEpoch: row.calcEpoch,
    legacyCalc: row.legacyCalc,
  };
}

export function normalizeWork(raw: Record<string, unknown>, sections?: Record<string, any> | null): StrategyWork {
  const eq = Array.isArray(raw.equity) ? (raw.equity as [number, number][]) : [];
  const dd = Array.isArray(raw.drawdown) ? (raw.drawdown as [number, number][]) : [];
  const bench = Array.isArray(raw.benchmark) ? (raw.benchmark as [number, number][]) : [];
  const instruments = Array.isArray(raw.instruments) ? (raw.instruments as StrategyWork["instruments"]) : [];
  const firstInst = instruments?.[0];
  const rawCosts = (raw.costs && typeof raw.costs === "object" ? raw.costs : {}) as Record<string, unknown>;
  const costs: Costs = {
    fees: Number(rawCosts.fees ?? 0),
    tax: Number(rawCosts.tax ?? 0),
    spread: Number(rawCosts.spread ?? 0),
    impact: Number(rawCosts.impact ?? 0),
    funding: Number(rawCosts.funding ?? 0),
    swap: Number(rawCosts.swap ?? 0),
    borrow: Number(rawCosts.borrow ?? 0),
    total: Number(rawCosts.total ?? 0),
    gross: Number(rawCosts.gross ?? 0),
    net: Number(rawCosts.net ?? 0),
    incomplete: Array.isArray(rawCosts.incomplete) ? (rawCosts.incomplete as Costs["incomplete"]) : [],
  };
  const stats = normalizeStats((raw.stats ?? {}) as Record<string, unknown>) ?? {
    totalReturn: null, cagr: null, maxDrawdown: null, sharpe: null, overBenchmark: null, costsAYear: null,
    trades: 0, sortino: null, volatility: null, calmar: null, winRate: null, profitFactor: null,
  };
  const warnings = Array.isArray(raw.warnings)
    ? raw.warnings.map(w => typeof w === "string" ? w : String((w as {message?: unknown})?.message ?? JSON.stringify(w)))
    : [];
  const instRows = Array.isArray(raw.byInstrument)
    ? (raw.byInstrument as Record<string, unknown>[])
    : Array.isArray(sections?.instruments?.rows)
      ? (sections!.instruments.rows as Record<string, unknown>[])
      : [];
  const byInstrument: ContributionRow[] = instRows.map(r => {
    const fees = toNum(r.fees);
    const totalCosts = toNum(r.costs);
    const computedCosts = totalCosts ?? (
      fees !== null || r.tax != null || r.spread != null || r.impact != null || r.funding != null || r.swap != null || r.borrow != null
        ? (fees ?? 0) + (toNum(r.tax) ?? 0) + (toNum(r.spread) ?? 0) + (toNum(r.impact) ?? 0) + (toNum(r.funding) ?? 0) + (toNum(r.swap) ?? 0) + (toNum(r.borrow) ?? 0)
        : null
    );
    return {
      name: String(r.instrument ?? ""),
      instrumentId: typeof r.instrumentId === "string" ? r.instrumentId : undefined,
      nativeInstrument: String(r.instrumentId ?? r.instrument ?? ""),
      sector: typeof r.sector === "string" ? r.sector : null,
      pnl: toNum(r.pnl),
      fees,
      costs: computedCosts,
      gross: toNum(r.gross),
      trades: typeof r.trades === "number" ? r.trades : 0,
    };
  });
  const kind: "single" | "multi" = raw.kind === "multi" || (instruments && instruments.length > 1) ? "multi" : "single";
  const work: StrategyWork = {
    kind,
    currency: String(raw.currency ?? "USD"),
    capital: Number(raw.capital ?? 100_000),
    annualization: Number(raw.annualization ?? 252),
    benchmarkLabel: String(raw.benchmarkLabel ?? t("Benchmark")),
    stats,
    span: eq.length >= 2 ? [eq[0][0], eq[eq.length - 1][0]] : null,
    tradesTotal: Number(raw.tradesTotal ?? stats.trades ?? 0),
    ordersTotal: Number(raw.ordersTotal ?? 0),
    logTotal: Number(raw.logTotal ?? 0),
    rebalancesTotal: Number(raw.rebalancesTotal ?? 0),
    costs,
    instrument: firstInst ? {id: firstInst.instrumentId, symbol: firstInst.symbol, type: firstInst.market ?? firstInst.assetClass ?? ""} : null,
    instruments,
    instrumentCount: instruments?.length ?? (kind === "single" ? 1 : 0),
    warnings,
    assumptions: (raw.assumptions && typeof raw.assumptions === "object" ? raw.assumptions : null) as Record<string, unknown> | null,
    engineBuildId: typeof raw.engineBuildId === "string" ? raw.engineBuildId : null,
    reportProjection: (raw.reportProjection && typeof raw.reportProjection === "object" ? raw.reportProjection : null) as ReportProjection | null,
    intradayMetrics: normalizeIntradayMetrics(raw.intradayMetrics),
    barCount: toNum(raw.barCount),
    shortSample: raw.shortSample === true,
    shortSampleNotice: typeof raw.shortSampleNotice === "string" ? raw.shortSampleNotice : null,
    equity: eq,
    drawdown: dd,
    benchmark: bench,
    userStats: (raw.userStats && typeof raw.userStats === "object" ? raw.userStats : undefined) as Record<string, number> | undefined,
    ...(kind === "multi" ? {
      multi: {
        rebalancesTotal: Number(raw.rebalancesTotal ?? 0),
        holdings: [],
        holdingsTotal: 0,
        byInstrument,
      },
    } : {}),
  };
  work.figures = {equity: buildEquityFigure(work)};
  return work;
}

export const strategyApi = (ctx: ModuleContext) => {
  const lifecycle = createRunLifecycleApi(ctx);
  const { quant, readRunTableRaw: readTableRaw } = lifecycle;

  return {
    runs: async (objectId: string): Promise<{items: StrategyRunRow[]; total: number}> => {
      const items = await lifecycle.listRunsRaw(objectId);
      return {
        items: items.map(item => normalizeRunRow(item)),
        total: items.length,
      };
    },

    runSummary: async (runId: string, cell?: number | null): Promise<StrategyRun> => {
      const raw = await lifecycle.readRunPart<Record<string, unknown>>(runId, {part: "summary", ...(cell != null ? {cell} : {})});
      return normalizeRunSummary(raw);
    },

    work: async (runId: string, cell?: number | null): Promise<{work: StrategyWork; reportBuilt: boolean}> => {
      try {
        const raw = await lifecycle.readRunPart<{data?: Record<string, unknown> | null; reportBuilt?: boolean}>(
          runId,
          {part: "work", ...(cell != null ? {cell} : {})},
        );
        if (raw.reportBuilt === false || !raw.data) {
          return {work: normalizeWork({}), reportBuilt: false};
        }
        return {work: normalizeWork(raw.data), reportBuilt: true};
      } catch (reason) {
        if (reason instanceof ContractError && reason.code === "not_found") {
          return {work: normalizeWork({}), reportBuilt: false};
        }
        throw reason;
      }
    },

    results: async (runId: string, compareTo?: string[], cell?: number | null, signal?: AbortSignal): Promise<ResultsViewData> => {
      const raw = await lifecycle.readRunPart<{
        data?: {
          toc?: {id: string; title: string}[];
          sections?: Record<string, any>;
          work?: Record<string, unknown>;
          reportProjection?: ReportProjection | null;
          lookaheadBadge?: LookaheadBadge | null;
          compared?: ResultsViewData["compared"];
        };
        reportBuilt?: boolean;
      }>(runId, {
        part: "results",
        ...(compareTo && compareTo.length ? {compareTo: compareTo.slice(0, 3).join(",")} : {}),
        ...(cell != null ? {cell} : {}),
      }, signal);
      const payload = raw.data ?? {};
      const sections = payload.sections ?? {};
      const toc = Array.isArray(payload.toc) ? payload.toc : [];
      const work = payload.work ? normalizeWork(payload.work, sections) : null;
      return {
        runId,
        sections,
        missing: {},
        figuresFailed: {},
        toc,
        lookaheadBadge: payload.lookaheadBadge ?? null,
        reportProjection: payload.reportProjection ?? work?.reportProjection ?? null,
        work,
        ...(Array.isArray(payload.compared) ? {compared: payload.compared} : {}),
      };
    },

    monteCarlo: async (runId: string, simulations = 500, seed = 42, cell?: number | null): Promise<MonteCarloResult | null> => {
      const raw = await lifecycle.readRunPart<{data?: MonteCarloResult | null; reportBuilt?: boolean}>(
        runId,
        {part: "monte_carlo", simulations, seed, ...(cell != null ? {cell} : {})},
      );
      return raw.data ?? null;
    },

    readAnalysis: async <T>(runId: string, part: "lookahead" | "by_year" | "strategy_cost_sensitivity" | "verify_on_ticks", cell?: number | null): Promise<T | null> => {
      const raw = await lifecycle.readRunPart<{data?: T & {computed?: boolean}}>(runId, {part, cell: cell ?? undefined});
      if (!raw.data || raw.data.computed === false) return null;
      return raw.data;
    },

    analyze: (input: AnalyzeRun, onProgress?: (progress: TaskProgress) => void) =>
      lifecycle.analyzeRunTask(input, onProgress),

    startSingle: (objectId: string, onProgress?: (progress: TaskProgress) => void, overrides?: RunLaunchOverrides) =>
      lifecycle.startRunTask({
        mode: "single",
        objectId,
        ...(overrides?.autoFillTicks ? {autoFillTicks: true} : {}),
        ...(overrides?.autoFillFinancials ? {autoFillFinancials: true} : {}),
        ...(overrides?.cacheOnly ? {cacheOnly: true} : {}),
        ...(overrides?.source ? {source: overrides.source} : {}),
        ...(overrides?.depthConflictResolution ? {depthConflictResolution: overrides.depthConflictResolution} : {}),
      }, onProgress),

    startSweep: (
      objectId: string,
      axes: [Axis, ...Axis[]],
      metric?: string,
      ofRunId?: string,
      onProgress?: (progress: TaskProgress) => void,
      overrides?: RunLaunchOverrides,
    ) =>
      lifecycle.startRunTask({
        mode: "sweep",
        objectId,
        axes,
        ...(metric ? {metric} : {}),
        ...(ofRunId ? {ofRunId} : {}),
        ...(overrides?.autoFillTicks ? {autoFillTicks: true} : {}),
        ...(overrides?.autoFillFinancials ? {autoFillFinancials: true} : {}),
        ...(overrides?.cacheOnly ? {cacheOnly: true} : {}),
        ...(overrides?.source ? {source: overrides.source} : {}),
        ...(overrides?.depthConflictResolution ? {depthConflictResolution: overrides.depthConflictResolution} : {}),
      }, onProgress),

    startWalkForward: (
      objectId: string,
      axes: [Axis, ...Axis[]],
      config: {
        windowType: "anchored" | "rolling";
        unit?: "hour" | "day" | "week" | "month";
        trainLength?: number;
        testLength?: number;
        trainMonths?: number;
        testMonths?: number;
        warmupBars?: number | null;
        warmupDuration?: string | null;
        pickBy: "sharpe" | "cagr" | "calmar";
      },
      onProgress?: (progress: TaskProgress) => void,
      overrides?: RunLaunchOverrides,
    ) => {
      const unit = config.unit ?? "month";
      const trainLength = config.trainLength ?? config.trainMonths ?? 12;
      const testLength = config.testLength ?? config.testMonths ?? 3;
      return lifecycle.startRunTask({
        mode: "walk_forward",
        objectId,
        axes,
        windowType: config.windowType,
        unit,
        trainLength,
        testLength,
        ...(unit === "month" ? {trainMonths: trainLength, testMonths: testLength} : {}),
        ...(config.warmupBars != null ? {warmupBars: config.warmupBars} : {}),
        ...(config.warmupDuration?.trim() ? {warmupDuration: config.warmupDuration.trim()} : {}),
        pickBy: config.pickBy,
        ...(overrides?.autoFillTicks ? {autoFillTicks: true} : {}),
        ...(overrides?.autoFillFinancials ? {autoFillFinancials: true} : {}),
        ...(overrides?.cacheOnly ? {cacheOnly: true} : {}),
        ...(overrides?.source ? {source: overrides.source} : {}),
        ...(overrides?.depthConflictResolution ? {depthConflictResolution: overrides.depthConflictResolution} : {}),
      }, onProgress);
    },

    cancelRun: lifecycle.cancelRun,
    cancelTask: lifecycle.cancelTask,
    annotate: lifecycle.annotateRun,
    deleteRun: lifecycle.deleteRun,
    publishSnapshot: lifecycle.publishRunSnapshot,
    switchRef: lifecycle.switchLibraryRef,

    createNotebookFromRun: (runId: string, cell: number | null, name: string) =>
      quant.create_object({kind: "notebook", name, fromRun: {runId, ...(cell != null ? {cell} : {})}}),

    // Tables (mapped from positional TablePage arrays into typed records)
    trades: async (
      runId: string,
      input: {offset?: number; limit?: number; side?: string; exit?: string; losing?: boolean; since?: number; until?: number; id?: number; cell?: number | null} = {},
    ): Promise<Page<Trade>> => {
      const filter: Record<string, unknown> = {};
      if (input.side === "Long" || input.side === "Short") filter.side = input.side;
      if (input.exit && input.exit !== "any") filter.exitBy = input.exit;
      if (input.id !== undefined) filter.id = input.id;
      if (input.losing) filter.losing = true;
      const start = input.since ? new Date(input.since).toISOString() : undefined;
      const end = input.until ? new Date(input.until).toISOString() : undefined;
      const page = await readTableRaw<Record<string, unknown>>(runId, "trades", {
        cell: input.cell,
        start,
        end,
        filter,
        cursor: input.offset ? String(input.offset) : null,
        limit: input.limit ?? 200,
      });
      const rows: Trade[] = page.rows.map((r, idx) => {
        const rawPosId = r.positionId ?? r.position_id;
        const positionId = rawPosId != null && String(rawPosId) !== "" && String(rawPosId) !== "0" ? String(rawPosId) : null;
        const rawEntryTag = r.entryTag ?? r.entry_tag;
        const entryTag = typeof rawEntryTag === "string" && rawEntryTag.trim() ? rawEntryTag.trim() : null;
        return {
          id: Number(r.id ?? idx + 1),
          positionId,
          entryTag,
          instrument: String(r.instrument ?? ""),
          instrumentId: typeof r.instrumentId === "string" ? r.instrumentId : undefined,
          nativeInstrument: String(r.instrumentId ?? r.nativeInstrument ?? r.instrument ?? ""),
          side: String(r.side ?? "Long").toLowerCase().startsWith("s") ? "Short" : "Long",
          entry: Number(r.entry ?? 0),
          exit: toNum(r.exit),
          entryPrice: Number(r.entryPrice ?? 0),
          exitPrice: toNum(r.exitPrice),
          exitBy: String(r.exitBy ?? r.exitReason ?? "signal"),
          qty: Number(r.qty ?? 0),
          pnl: toNum(r.pnl),
          ret: toNum(r.ret ?? r.returnPct),
          fees: toNum(r.fees),
          spread: toNum(r.spread),
          impact: toNum(r.impact),
          funding: toNum(r.funding),
          swap: toNum(r.swap),
          mae: toNum(r.mae),
          mfe: toNum(r.mfe),
          bars: toNum(r.bars),
          days: toNum(r.days),
        };
      });
      return {...page, rows};
    },

    orders: async (runId: string, input: {offset?: number; limit?: number; status?: string; cell?: number | null} = {}): Promise<Page<Record<string, any>>> => {
      const filter: Record<string, unknown> = {};
      if (input.status && input.status !== "All") filter.status = input.status;
      return readTableRaw<Record<string, any>>(runId, "orders", {
        cell: input.cell,
        filter,
        cursor: input.offset ? String(input.offset) : null,
        limit: input.limit ?? 200,
      });
    },

    fills: async (runId: string, input: {offset?: number; limit?: number; cell?: number | null} = {}): Promise<Page<FillRow>> => {
      const page = await readTableRaw<Record<string, unknown>>(runId, "fills", {
        cell: input.cell,
        cursor: input.offset ? String(input.offset) : null,
        limit: input.limit ?? 500,
      });
      return {
        ...page,
        rows: page.rows.map((r, idx) => ({
          fillId: String(r.fillId ?? r.fill_id ?? idx + 1),
          orderId: String(r.orderId ?? r.order_id ?? ""),
          instrument: String(r.instrument ?? r.symbol ?? ""),
          instrumentId: typeof r.instrumentId === "string" ? r.instrumentId : null,
          barIdx: toNum(r.barIdx ?? r.bar_idx),
          time: toNum(r.time ?? r.barOpenTime),
          side: String(r.side ?? ""),
          price: toNum(r.price),
          quantity: toNum(r.quantity ?? r.qty),
          fee: toNum(r.fee ?? r.fees),
          tax: toNum(r.tax),
          spread: toNum(r.spread),
          impact: toNum(r.impact),
          tag: typeof r.tag === "string" && r.tag ? r.tag : null,
          positionId: r.positionId != null && String(r.positionId) !== "" ? String(r.positionId) : null,
        })),
      };
    },

    ledger: async (runId: string, input: {offset?: number; limit?: number; cell?: number | null} = {}): Promise<Page<LedgerRow>> => {
      const page = await readTableRaw<Record<string, unknown>>(runId, "ledger", {
        cell: input.cell,
        cursor: input.offset ? String(input.offset) : null,
        limit: input.limit ?? 500,
      });
      return {
        ...page,
        rows: page.rows.map(r => ({
          time: toNum(r.time),
          barIdx: toNum(r.barIdx ?? r.bar_idx),
          instrument: typeof r.instrument === "string" && r.instrument ? r.instrument : null,
          kind: String(r.kind ?? ""),
          amount: toNum(r.amount),
          currency: typeof r.currency === "string" && r.currency ? r.currency : null,
          rate: toNum(r.rate),
          detail: typeof r.detail === "string" && r.detail ? r.detail : null,
        })),
      };
    },

    log: async (runId: string, input: {offset?: number; limit?: number; kind?: string | string[]; since?: number; cell?: number | null} = {}): Promise<Page<LogLine>> => {
      const filter: Record<string, unknown> = {};
      if (Array.isArray(input.kind)) {
        if (input.kind.length > 0) filter.kind = input.kind;
      } else if (input.kind) {
        filter.kind = input.kind;
      }
      const start = input.since ? new Date(input.since).toISOString() : undefined;
      const page = await readTableRaw<Record<string, unknown>>(runId, "log", {
        cell: input.cell,
        start,
        filter,
        cursor: input.offset ? String(input.offset) : null,
        limit: input.limit ?? 500,
      });
      return {
        ...page,
        rows: page.rows.map(r => ({
          t: Number(r.t ?? r.time ?? 0),
          instrument: typeof r.instrument === "string" ? r.instrument : null,
          kind: String(r.kind ?? "Info"),
          text: String(r.text ?? r.message ?? ""),
          trade: typeof r.trade === "number" ? r.trade : undefined,
        })),
      };
    },

    rebalances: async (runId: string, input: {offset?: number; limit?: number; since?: number; until?: number; cell?: number | null} = {}): Promise<Page<Rebalance>> => {
      const start = input.since ? new Date(input.since).toISOString() : undefined;
      const end = input.until ? new Date(input.until).toISOString() : undefined;
      const page = await readTableRaw<Record<string, unknown>>(runId, "rebalances", {
        cell: input.cell,
        start,
        end,
        cursor: input.offset ? String(input.offset) : null,
        limit: input.limit ?? 50,
      });
      const parseObj = (val: unknown): Record<string, number> | null => {
        if (val && typeof val === "object" && !Array.isArray(val)) return val as Record<string, number>;
        if (typeof val === "string" && val.trim().startsWith("{")) {
          try {
            const parsed = JSON.parse(val);
            if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed as Record<string, number>;
          } catch {
            return null;
          }
        }
        return null;
      };
      const parseArr = <T,>(val: unknown): T[] => {
        if (Array.isArray(val)) return val as T[];
        if (typeof val === "string" && val.trim().startsWith("[")) {
          try {
            const parsed = JSON.parse(val);
            if (Array.isArray(parsed)) return parsed as T[];
          } catch {
            return [];
          }
        }
        return [];
      };
      return {
        ...page,
        rows: page.rows.map(r => ({
          at: Number(r.at ?? r.time ?? 0),
          targets: parseObj(r.targets) ?? {},
          ranks: parseObj(r.ranks) ?? undefined,
          values: parseObj(r.values) ?? undefined,
          actual: parseObj(r.actual) ?? {},
          count: Number(r.count ?? r.orderCount ?? 0),
          unfilled: parseArr<Rebalance["unfilled"][number]>(r.unfilled),
          skipped: typeof r.skipped === "string" ? r.skipped : null,
          orders: parseArr<Rebalance["orders"][number]>(r.orders),
        })),
      };
    },
  };
};

export type StrategyApi = ReturnType<typeof strategyApi>;
