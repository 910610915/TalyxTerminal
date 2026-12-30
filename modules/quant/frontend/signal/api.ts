import { allPages } from "../shared/pages";
/* Signal Research API adapter over Quant's 25 public actions + uncompacted UI run routes.
   Supports all 4 modes: formula | multi_factor | tabular_ml | code, plus 6+1 tabs and Plot figure builders. */
import { t } from "../i18n";
import type { ModuleContext } from "@talyx/sdk";
import { normalizeDataSettings, type DataSettings, type ObjectDetail, type ObjectRef, type Parameter, type ParameterError, type RawFinancialSpec, type RunState } from "../objects";
import type { FundamentalsMeta, FundamentalsNotice } from "../shared/FundamentalsControls";
import type { PlotFigure } from "../chart/Plot";
import type { CapabilityOption } from "../shared/CapabilityOptionList";
import {
  ACTIVE_RUN_STATES,
  createRunLifecycleApi,
  extractRunMessage,
  formatLookaheadBadge,
  isLookaheadLeak,
  isRunActive,
  isRunCompleted,
  normalizeCalcEpoch,
  toFiniteNumber,
} from "../shared/runApi";
import type { TaskProgress } from "../shared/tasks";
import { dataDiffEntries, refDiffEntries, type DiffEntry } from "../shared/Workbench";

export { isLookaheadLeak };

export type SignalMode = "formula" | "multi_factor" | "tabular_ml" | "code";

export const SIGNAL_MODES: SignalMode[] = ["formula", "multi_factor", "tabular_ml", "code"];

export interface OperatorSpec {
  name: string;
  group: string;
  signature: string;
  help: string;
}

export interface FieldSpec {
  name: string;
  group: string;
  label: string;
  cadence?: string;
  help: string;
}

export interface SignalOptions {
  effective: {run: Record<string, unknown>; params: Record<string, unknown>};
  mode: SignalMode;
  modes: SignalMode[];
  operators: string[];
  operatorSpecs: OperatorSpec[];
  fields: string[];
  fieldSpecs?: FieldSpec[];
  markets?: string[];
  universeResolved?: boolean;
  alpha158Count: number;
  returnClocks: ("close_to_close" | "next_open_to_next_open")[];
  algorithms: ("lightgbm" | "xgboost" | "catboost" | "ridge" | "lasso" | "linear")[];
  minNames: number;
  parameters: Parameter[];
  codeErrors: ParameterError[];
  timeframes?: CapabilityOption[];
}

export interface FormulaError {
  kind: string;
  at: number;
  length: number;
  offset?: number;
  message: string;
  fix?: string;
}

export interface FormulaWarning {
  code: string;
  severity: string;
  fields: string[];
  symbols: string[];
  count: number;
  message: string;
}

export interface FormulaValidation {
  valid: boolean;
  errors: FormulaError[];
  warnings: FormulaWarning[];
  operators: string[];
  fields: string[];
}

export interface CorrelationMatrix {
  names: string[];
  matrix: (number | null)[][];
}

export interface SignalInputIssue {
  field?: string;
  code?: string;
  severity?: string;
  package?: string;
  displayName?: string;
  estimatedDownloadMb?: number;
  builtInAlternatives?: string[];
  settingsSection?: string;
  message: string;
}

export interface SignalInputsPreflight {
  valid: boolean;
  issues: SignalInputIssue[];
  frozen: boolean;
  freezeId: string | null;
  barCount: number | null;
  purgeGapBars: number;
  minRequiredBars: number | null;
  rollingSplitCount: number | null;
  coverage: { requested: number; covered: number; start: string | null; end: string | null } | null;
  correlationMatrix: CorrelationMatrix | null;
  collinearPairs: { left: string; right: string; correlation: number }[];
  estimatedBytes: number | null;
  memoryBudgetBytes: number | null;
  notice: string | null;
}

export interface LookaheadBadge {
  status: "clean" | "leak_detected" | "mismatch" | "inconclusive" | string;
  checkedAt?: number;
  maxDiff?: number;
  offendingDays?: string[];
  cutoffs?: unknown[];
  description?: string;
}

export interface SignalMetrics {
  rankIc: number | null;
  icir: number | null;
  longShortNet: number | null;
  turnover: number | null;
  longShortGross?: number | null;
  sharpe?: number | null;
  maxDrawdown?: number | null;
  effectivePortfolioMode?: "long_short" | "long_only";
  requestedPortfolioMode?: "auto" | "long_short" | "long_only";
  shortRestrictedMarket?: boolean;
  topGroupNet?: number | null;
  topGroupGross?: number | null;
  topGroupSharpe?: number | null;
  topGroupMaxDrawdown?: number | null;
  equalWeightBenchmark?: number | null;
  excessReturn?: number | null;
  informationRatio?: number | null;
  tradingCost?: number | null;
  borrowCost?: number | null;
  fundingCost?: number | null;
  stampDutyCost?: number | null;
  neweyWestT?: number | null;
  icPositiveRate?: number | null;
  breakEvenBps?: number | null;
  predictedDays?: number;
  labelledDays?: number;
  validIcDays?: number;
  constantPredictionDays?: number;
  minNames?: number;
  returnClock?: string;
  shortSample?: boolean;
  returnDays?: number;
}

export interface SignalWarning {
  kind?: string;
  symbols?: string[];
  message: string;
}

export interface SignalRunRow {
  id: string;
  number: number;
  runKind: string;
  state: RunState | "queued";
  stage?: string | null;
  createdAt: number;
  endedAt: number | null;
  mode?: SignalMode;
  metrics: SignalMetrics | null;
  note: string;
  starred: boolean;
  lookaheadBadge: LookaheadBadge | null;
  publishedVersions: { itemId?: string; versionId?: string; version?: number }[];
  message: string | null;
  formula?: string | null;
  calcEpoch?: number | null;
  legacyCalc?: boolean;
}

export interface SignalRunSummary extends SignalRunRow {
  objectId: string;
  editableObjectId?: string | null;
  freezeId: string | null;
  untilLatest: boolean;
  resolvedUntil: string | null;
  symbols: { requested?: number; used?: number; dropped?: unknown[]; instruments?: Record<string, unknown>[] } | null;
  warnings: SignalWarning[];
  projectDigest?: string | null;
  settings: {
    mode?: SignalMode;
    formula?: string;
    data?: DataSettings;
    params?: Record<string, unknown>;
    run?: Record<string, unknown>;
    libraryInputs?: Record<string, string | null>;
  };
}

export interface SignalDailyRow {
  date: string;
  rankIc: number | null;
  longShortGross: number | null;
  longShortNet: number | null;
  turnover: number | null;
  validNames: number | null;
}

export interface SignalCostBreakdown {
  tradingCost?: number | null;
  borrowCost?: number | null;
  fundingCost?: number | null;
  stampDutyCost?: number | null;
}

export interface SignalReturnsTab {
  longShortExposure?: number;
  effectivePortfolioMode?: "long_short" | "long_only";
  requestedPortfolioMode?: "auto" | "long_short" | "long_only";
  shortRestrictedMarket?: boolean;
  diagnostics?: {
    eventPath: {offset: number; [key: string]: number | null}[];
    forward: {group: string; mean: number | null; observations: number}[];
    spread: number | null;
    pairedSpreads: number;
  };
  dates: string[];
  groups: Record<string, (number | null)[]>;
  longShortGross: (number | null)[];
  longShortNet: (number | null)[];
  topGroupNet?: (number | null)[];
  equalWeightCurve?: (number | null)[];
  excessCurve?: (number | null)[];
  annual: { year: number; whole?: boolean; rankIc?: number | null; longShortNet?: number | null; topGroupNet?: number | null; excessReturn?: number | null; t?: number | null; days?: number | null; sharpe?: number | null; validDays?: number }[];
  longShortGrossAnnualized: number | null;
  longShortNetAnnualized: number | null;
  topGroupNetAnnualized?: number | null;
  topGroupGrossAnnualized?: number | null;
  topGroupSharpe?: number | null;
  topGroupMaxDrawdown?: number | null;
  equalWeightBenchmarkAnnualized?: number | null;
  excessReturnAnnualized?: number | null;
  informationRatio?: number | null;
  costBreakdown?: SignalCostBreakdown | null;
  includeFunding?: boolean;
  includeStampDuty?: boolean;
  enforcePriceLimits?: boolean;
  fundingMarkFallbackNotice?: string | null;
  premiumDerivedNotice?: string | null;
  sharpe: number | null;
  maxDrawdown: number | null;
  shortSample?: boolean;
  returnDays?: number;
  fundamentalsNotice?: FundamentalsNotice | null;
}

export interface SignalIcTab {
  dates: string[];
  dailyIc: (number | null)[];
  cumulativeIc: (number | null)[];
  monthly: { year: number; month: number; rankIc: number }[];
  decay: { holding: number; rankIc: number | null; validIcDays: number }[];
  minNames: number;
  rankIc: number | null;
  icir: number | null;
  neweyWestT: number | null;
  icPositiveRate: number | null;
  predictedDays: number;
  labelledDays: number;
  pairedPeriods?: number;
  validIcDays: number;
  constantPredictionDays: number;
  constantDayNotice: string | null;
}

export interface SignalTurnoverTab {
  dates: string[];
  dailyTurnover: (number | null)[];
  meanDailyTurnover: number | null;
  annualizedTurnover: number | null;
  breakEvenBps: number | null;
  costBps: number;
  borrowPct: number;
  effectivePortfolioMode?: "long_short" | "long_only";
  tradingCost?: number | null;
  borrowCost?: number | null;
  fundingCost?: number | null;
  stampDutyCost?: number | null;
  includeFunding?: boolean;
  includeStampDuty?: boolean;
  enforcePriceLimits?: boolean;
}

export interface SignalIndustrySizeTab {
  byIndustry: { industry: string; rankIc: number | null; validDays: number; meanNames: number | null }[];
  bySize: { bucket: string; rankIc: number | null; validDays: number }[];
  sizeIsProxy: boolean;
}

export interface SignalStylesTab {
  version: string;
  definitions: Record<string, string> | { name?: string; style?: string; description?: string }[];
  exposures: { style: string; exposure: number | null; validDays: number }[];
  correlationMatrix: CorrelationMatrix | null;
  featureImportance: { feature: string; importance: number }[] | null;
}

export interface CrossSectionRow {
  availableAt?: string;
  instrument?: string;
  date: string;
  symbol: string;
  value: number;
  forwardReturn: number | null;
}

export interface SignalOverlayTab {
  latestDate: string | null;
  crossSection: CrossSectionRow[];
  settings: Record<string, unknown>;
  markets?: string[];
  staleRemoved: Record<string, unknown>;
  delistedSymbols: string[];
  fundamentalsMeta?: FundamentalsMeta | null;
}

export interface SignalWindowsTab {
  missingPeriods?: number;
  windows?: {
    window: number;
    trainStart: string;
    trainEnd: string;
    valStart: string | null;
    valEnd: string | null;
    testStart: string;
    testEnd: string;
    trainSamples: number;
    skipped?: string | null;
    predictionSamples?: number;
    effectiveStart?: string | null;
    effectiveEnd?: string | null;
    rankIc: number | null;
    baselineRankIc: number | null;
  }[];
  baselineRankIc?: number | null;
  modelRankIc?: number | null;
  factorWeights?: {
    names: string[];
    latest: Record<string, number | null>;
    mean: Record<string, number | null>;
    lagBars: number | null;
    periods?: {date: string; count: number; weights: (number | null)[]}[];
  };
}

export interface SignalSections {
  returns?: SignalReturnsTab;
  ic?: SignalIcTab;
  turnover?: SignalTurnoverTab;
  industrySize?: SignalIndustrySizeTab;
  styles?: SignalStylesTab;
  overlay?: SignalOverlayTab;
  windows?: SignalWindowsTab;
}

export interface SignalResultsBundle {
  runId: string;
  sections: SignalSections;
  metrics: SignalMetrics;
  warnings: SignalWarning[];
  lookaheadBadge: LookaheadBadge | null;
  work: {
    metrics: SignalMetrics;
    warnings: SignalWarning[];
    symbols: SignalRunSummary["symbols"];
    daily: SignalDailyRow[];
  } | null;
}

export interface SignalLibraryCandidate {
  itemId: string;
  name: string;
  latestVersionId: string;
  latestVersion: number;
  versions: { versionId: string; version: number; publishedAt: number; rowCount?: number }[];
}

export interface MultiFactorInput {
  versionId: string;
  name?: string;
  itemId?: string;
  version?: number;
}

export type SignalTabId = "returns" | "ic" | "turnover" | "industrySize" | "styles" | "overlay" | "windows";

export const ACTIVE_STATES: readonly string[] = ACTIVE_RUN_STATES;
export const isSignalActive = isRunActive;
export const isSignalUsable = isRunCompleted;

/** Report order: 6 common sections (omitting Industry & size on non-equity universes) + 1 conditional section (windows). */
export function signalResultTabs(
  sections: SignalSections | null | undefined,
  opts?: { hasEquity?: boolean },
): { value: SignalTabId; label: string }[] {
  const hasIndustryRows = Boolean(sections?.industrySize?.byIndustry && sections.industrySize.byIndustry.length > 0);
  const showIndustrySize = opts?.hasEquity !== undefined ? (opts.hasEquity || hasIndustryRows) : true;
  const base: { value: SignalTabId; label: string }[] = [
    { value: "returns", label: t("Returns & portfolio") },
    { value: "ic", label: t("IC") },
    { value: "turnover", label: t("Turnover & costs") },
    ...(showIndustrySize ? [{ value: "industrySize" as const, label: t("Industry & size") }] : []),
    { value: "styles", label: t("Styles & similarity") },
    { value: "overlay", label: t("Price overlay & settings") },
  ];
  if (sections?.windows && (sections.windows.windows?.length || sections.windows.factorWeights)) {
    base.push({ value: "windows", label: t("Rolling windows & baseline") });
  }
  return base;
}

/** Default Signal Results chapter: fall back to IC when portfolio returns are absent but IC diagnostics exist. */
export function defaultSignalTab(bundle: SignalResultsBundle | null | undefined): SignalTabId {
  const returns = bundle?.sections?.returns;
  const hasReturns = Boolean(
    buildQuantileFigure(returns)
    || returns?.annual?.length
    || returns?.diagnostics?.forward?.length
    || returns?.longShortNetAnnualized != null,
  );
  if (hasReturns) return "returns";
  const ic = bundle?.sections?.ic;
  if (ic && (ic.dates?.length || ic.rankIc != null || ic.decay?.length)) return "ic";
  return "returns";
}

export function signalModeLabel(mode: SignalMode): string {
  switch (mode) {
    case "formula": return t("Formula");
    case "multi_factor": return t("Multi-factor");
    case "tabular_ml": return t("Tabular ML");
    case "code": return t("Code");
  }
}

export const lookaheadPlainText = formatLookaheadBadge;

const toNum = toFiniteNumber;

function normalizeMetrics(raw: Record<string, unknown> | null | undefined): SignalMetrics | null {
  if (!raw || typeof raw !== "object") return null;
  const effMode = raw.effectivePortfolioMode === "long_only" || raw.effectivePortfolioMode === "long_short"
    ? raw.effectivePortfolioMode
    : undefined;
  const reqMode = raw.requestedPortfolioMode === "auto" || raw.requestedPortfolioMode === "long_only" || raw.requestedPortfolioMode === "long_short"
    ? raw.requestedPortfolioMode
    : undefined;
  return {
    rankIc: toNum(raw.rankIc),
    icir: toNum(raw.icir),
    longShortNet: toNum(raw.longShortNet),
    turnover: toNum(raw.turnover),
    longShortGross: toNum(raw.longShortGross),
    sharpe: toNum(raw.sharpe),
    maxDrawdown: toNum(raw.maxDrawdown),
    effectivePortfolioMode: effMode,
    requestedPortfolioMode: reqMode,
    shortRestrictedMarket: typeof raw.shortRestrictedMarket === "boolean" ? raw.shortRestrictedMarket : undefined,
    topGroupNet: toNum(raw.topGroupNet),
    topGroupGross: toNum(raw.topGroupGross),
    topGroupSharpe: toNum(raw.topGroupSharpe),
    topGroupMaxDrawdown: toNum(raw.topGroupMaxDrawdown),
    equalWeightBenchmark: toNum(raw.equalWeightBenchmark),
    excessReturn: toNum(raw.excessReturn),
    informationRatio: toNum(raw.informationRatio),
    tradingCost: toNum(raw.tradingCost),
    borrowCost: toNum(raw.borrowCost),
    fundingCost: toNum(raw.fundingCost),
    stampDutyCost: toNum(raw.stampDutyCost),
    neweyWestT: toNum(raw.neweyWestT),
    icPositiveRate: toNum(raw.icPositiveRate),
    breakEvenBps: toNum(raw.breakEvenBps),
    predictedDays: typeof raw.predictedDays === "number" ? raw.predictedDays : undefined,
    labelledDays: typeof raw.labelledDays === "number" ? raw.labelledDays : undefined,
    validIcDays: typeof raw.validIcDays === "number" ? raw.validIcDays : undefined,
    constantPredictionDays: typeof raw.constantPredictionDays === "number" ? raw.constantPredictionDays : undefined,
    minNames: typeof raw.minNames === "number" ? raw.minNames : undefined,
    returnClock: typeof raw.returnClock === "string" ? raw.returnClock : undefined,
    shortSample: typeof raw.shortSample === "boolean" ? raw.shortSample : undefined,
    returnDays: typeof raw.returnDays === "number" ? raw.returnDays : undefined,
  };
}

function normalizeWarnings(raw: unknown): SignalWarning[] {
  if (!Array.isArray(raw)) return [];
  return raw.map(item => {
    if (typeof item === "string") return { message: item };
    if (item && typeof item === "object") {
      const rec = item as Record<string, unknown>;
      return {
        kind: typeof rec.kind === "string" ? rec.kind : undefined,
        symbols: Array.isArray(rec.symbols) ? rec.symbols.map(String) : undefined,
        message: String(rec.message ?? JSON.stringify(rec)),
      };
    }
    return { message: String(item) };
  });
}

export function normalizeSignalRunRow(raw: Record<string, unknown>): SignalRunRow {
  const settings = (raw.settings && typeof raw.settings === "object" ? raw.settings : {}) as Record<string, unknown>;
  const nums = (raw.numbers ?? raw.metrics ?? null) as Record<string, unknown> | null;
  const msg = extractRunMessage(raw);
  return {
    id: String(raw.runId ?? raw.id ?? ""),
    number: typeof raw.number === "number" ? raw.number : 0,
    runKind: String(raw.runKind ?? "single"),
    state: (raw.state ?? "completed") as SignalRunRow["state"],
    stage: typeof raw.stage === "string" ? raw.stage : null,
    createdAt: typeof raw.createdAt === "number" ? raw.createdAt : 0,
    endedAt: typeof raw.endedAt === "number" ? raw.endedAt : null,
    mode: typeof settings.mode === "string" ? (settings.mode as SignalMode) : undefined,
    metrics: normalizeMetrics(nums),
    note: typeof raw.note === "string" ? raw.note : "",
    starred: Boolean(raw.starred),
    lookaheadBadge: (raw.lookaheadBadge && typeof raw.lookaheadBadge === "object" ? raw.lookaheadBadge : null) as LookaheadBadge | null,
    publishedVersions: Array.isArray(raw.publishedVersions) ? (raw.publishedVersions as SignalRunRow["publishedVersions"]) : [],
    message: msg,
    formula: typeof settings.formula === "string" ? settings.formula : null,
    ...normalizeCalcEpoch(raw),
  };
}

export function normalizeSignalRunSummary(raw: Record<string, unknown>): SignalRunSummary {
  const row = normalizeSignalRunRow(raw);
  const rawSettings = (raw.settings && typeof raw.settings === "object" ? raw.settings : {}) as SignalRunSummary["settings"];
  const settings: SignalRunSummary["settings"] = rawSettings.data
    ? { ...rawSettings, data: normalizeDataSettings(rawSettings.data) }
    : rawSettings;
  return {
    ...row,
    objectId: String(raw.objectId ?? ""),
    editableObjectId: typeof raw.editableObjectId === "string" ? raw.editableObjectId : raw.editableObjectId === null ? null : undefined,
    freezeId: typeof raw.freezeId === "string" ? raw.freezeId : null,
    untilLatest: raw.untilLatest !== false,
    resolvedUntil: typeof raw.resolvedUntil === "string" ? raw.resolvedUntil : null,
    symbols: (raw.symbols && typeof raw.symbols === "object" ? raw.symbols : null) as SignalRunSummary["symbols"],
    warnings: normalizeWarnings(raw.warnings),
    projectDigest: typeof raw.projectDigest === "string" ? raw.projectDigest : typeof raw.codeDigest === "string" ? raw.codeDigest : null,
    settings,
  };
}

// ---------------------------------------------------------------- Solid-surface Plot figure builders
export function portfolioBasis(tab: SignalReturnsTab): string {
  if (tab.effectivePortfolioMode === "long_only") {
    return t("Long only · top group vs equal-weight benchmark");
  }
  return tab.longShortExposure === 1
    ? t("Target exposure · 50% long / 50% short")
    : t("Legacy estimate · 100% long / 100% short");
}

export function eventFigure(diagnostics: NonNullable<SignalReturnsTab["diagnostics"]>): PlotFigure {
  const {eventPath, forward} = diagnostics;
  return {
    data: forward.map(({group}, index) => ({
      name: group, type: "scatter", mode: "lines",
      x: eventPath.map(point => point.offset), y: eventPath.map(point => point[group]),
      meta: {role: "group", index, of: forward.length, key: 'q:' + group},
    })),
    layout: {xaxis: {type: "linear"}, yaxis: {tickformat: ".1%"}, meta: {key: "signal-event-path"}},
  };
}

export function buildQuantileFigure(returnsTab: SignalReturnsTab | undefined, compareReturns?: SignalReturnsTab | null, compareNumber?: number): PlotFigure | null {
  if (!returnsTab || !returnsTab.dates?.length) return null;
  const traces: Record<string, unknown>[] = [];
  const groupKeys = Object.keys(returnsTab.groups ?? {});
  groupKeys.forEach((key, idx) => {
    const series = returnsTab.groups[key];
    if (!Array.isArray(series) || !series.length) return;
    traces.push({
      type: "scatter",
      mode: "lines",
      name: key,
      x: returnsTab.dates,
      y: series,
      meta: { role: "group", index: idx, of: groupKeys.length, key: `q:${key}` },
      line: { width: idx === 0 || idx === groupKeys.length - 1 ? 1.5 : 1.0 },
    });
  });
  const isLongOnly = returnsTab.effectivePortfolioMode === "long_only";
  if (isLongOnly) {
    if (Array.isArray(returnsTab.topGroupNet) && returnsTab.topGroupNet.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: t("Top group net"),
        x: returnsTab.dates,
        y: returnsTab.topGroupNet,
        meta: { role: "main", key: "top_net" },
        line: { width: 2.0 },
      });
    }
    if (Array.isArray(returnsTab.equalWeightCurve) && returnsTab.equalWeightCurve.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: t("Equal-weight benchmark"),
        x: returnsTab.dates,
        y: returnsTab.equalWeightCurve,
        meta: { role: "benchmark", key: "ew_bench" },
        line: { width: 1.4, dash: "dot" },
      });
    }
    if (Array.isArray(returnsTab.excessCurve) && returnsTab.excessCurve.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: t("Excess return"),
        x: returnsTab.dates,
        y: returnsTab.excessCurve,
        meta: { role: "secondary", key: "excess" },
        line: { width: 1.4, dash: "dash" },
      });
    }
    if (compareReturns?.dates?.length && Array.isArray(compareReturns.topGroupNet) && compareReturns.topGroupNet.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: `#${compareNumber ?? ""}`,
        x: compareReturns.dates,
        y: compareReturns.topGroupNet,
        meta: { role: "compare", key: "compare" },
        line: { width: 1.4, dash: "dash" },
      });
    }
  } else {
    if (Array.isArray(returnsTab.longShortNet) && returnsTab.longShortNet.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: t("Long-short net"),
        x: returnsTab.dates,
        y: returnsTab.longShortNet,
        meta: { role: "main", key: "ls_net" },
        line: { width: 2.0 },
      });
    }
    if (Array.isArray(returnsTab.longShortGross) && returnsTab.longShortGross.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: t("Long-short gross"),
        x: returnsTab.dates,
        y: returnsTab.longShortGross,
        meta: { role: "benchmark", key: "ls_gross" },
        line: { width: 1.2, dash: "dot" },
      });
    }
    if (compareReturns?.dates?.length && compareReturns.longShortExposure === returnsTab.longShortExposure && Array.isArray(compareReturns.longShortNet) && compareReturns.longShortNet.length) {
      traces.push({
        type: "scatter",
        mode: "lines",
        name: `#${compareNumber ?? ""}`,
        x: compareReturns.dates,
        y: compareReturns.longShortNet,
        meta: { role: "compare", key: "compare" },
        line: { width: 1.4, dash: "dash" },
      });
    }
  }
  if (!traces.some(trace => Array.isArray(trace.y) && trace.y.some(v => v != null))) return null;
  return {
    data: traces,
    layout: {
      xaxis: { type: "date" },
      yaxis: { tickformat: ".2f" },
      meta: { key: "signal-quantiles" },
    },
  };
}

export function buildIcFigure(icTab: SignalIcTab | undefined, mode: "cumulative" | "daily" = "cumulative"): PlotFigure | null {
  if (!icTab || !icTab.dates?.length) return null;
  const series = mode === "daily" ? icTab.dailyIc : icTab.cumulativeIc;
  if (!Array.isArray(series) || !series.length) return null;
  return {
    data: [
      {
        type: mode === "daily" ? "bar" : "scatter",
        ...(mode === "cumulative" ? { mode: "lines", line: { width: 1.7 } } : {}),
        name: mode === "daily" ? t("Daily Rank IC") : t("Cumulative Rank IC"),
        x: icTab.dates,
        y: series,
        meta: { role: "main", key: `ic:${mode}` },
      },
    ],
    layout: {
      xaxis: { type: "date" },
      yaxis: { zeroline: true },
      meta: { key: `signal-ic-${mode}` },
    },
  };
}

export function buildIcDecayFigure(icTab: SignalIcTab | undefined): PlotFigure | null {
  const decay = icTab?.decay ?? [];
  if (!decay.length) return null;
  return {
    data: [
      {
        type: "bar",
        name: t("Rank IC by holding"),
        x: decay.map(item => `${item.holding}d`),
        y: decay.map(item => item.rankIc),
        meta: { role: "main", key: "ic_decay" },
      },
    ],
    layout: {
      xaxis: { type: "category" },
      yaxis: { zeroline: true },
      meta: { key: "signal-ic-decay" },
    },
  };
}

export function buildTurnoverFigure(turnoverTab: SignalTurnoverTab | undefined): PlotFigure | null {
  if (!turnoverTab || !turnoverTab.dates?.length || !turnoverTab.dailyTurnover?.length) return null;
  return {
    data: [
      {
        type: "scatter",
        mode: "lines",
        name: t("Daily turnover"),
        x: turnoverTab.dates,
        y: turnoverTab.dailyTurnover.map(v => (typeof v === "number" ? v * 100 : null)),
        meta: { role: "main", key: "turnover" },
        line: { width: 1.5 },
      },
    ],
    layout: {
      xaxis: { type: "date" },
      yaxis: { ticksuffix: "%" },
      meta: { key: "signal-turnover" },
    },
  };
}

export function buildFeatureImportanceFigure(items: { feature: string; importance: number }[] | null | undefined): PlotFigure | null {
  if (!items || !items.length) return null;
  const top = items.slice(0, 20).reverse();
  return {
    data: [
      {
        type: "bar",
        orientation: "h",
        name: t("Importance"),
        y: top.map(row => row.feature),
        x: top.map(row => row.importance * 100),
        meta: { role: "main", key: "feat_imp" },
      },
    ],
    layout: {
      xaxis: { ticksuffix: "%" },
      yaxis: { type: "category" },
      meta: { key: "signal-feat-imp" },
    },
  };
}

// ---------------------------------------------------------------- Signal API client
export const signalApi = (ctx: ModuleContext) => {
  const lifecycle = createRunLifecycleApi(ctx);
  const { quant } = lifecycle;

  return {
    readOptions: async (objectId: string): Promise<SignalOptions> => {
      const res = (await quant.read_object({ objectId, part: "options" })) as Record<string, unknown>;
      return {
        mode: res.mode as SignalMode,
        effective: res.effective as SignalOptions["effective"],
        modes: (Array.isArray(res.modes) ? res.modes : SIGNAL_MODES) as SignalMode[],
        operators: Array.isArray(res.operators) ? res.operators.map(String) : [],
        operatorSpecs: Array.isArray(res.operatorSpecs) ? (res.operatorSpecs as OperatorSpec[]) : [],
        fields: Array.isArray(res.fields) ? res.fields.map(String) : [],
        fieldSpecs: Array.isArray(res.fieldSpecs) ? (res.fieldSpecs as FieldSpec[]) : undefined,
        alpha158Count: typeof res.alpha158Count === "number" ? res.alpha158Count : 157,
        returnClocks: (Array.isArray(res.returnClocks) ? res.returnClocks : ["close_to_close", "next_open_to_next_open"]) as SignalOptions["returnClocks"],
        algorithms: res.algorithms as SignalOptions["algorithms"],
        minNames: typeof res.minNames === "number" ? res.minNames : 3,
        parameters: Array.isArray(res.parameters) ? (res.parameters as Parameter[]) : [],
        codeErrors: Array.isArray(res.codeErrors) ? (res.codeErrors as ParameterError[]) : [],
        timeframes: Array.isArray(res.timeframes) ? (res.timeframes as CapabilityOption[]) : undefined,
      };
    },

    validateFormula: async (formula: string, objectId?: string, rawFinancials?: RawFinancialSpec[] | null): Promise<FormulaValidation> => {
      const hasRawOverride = rawFinancials !== undefined;
      const cappedRaw = Array.isArray(rawFinancials) ? rawFinancials.slice(0, 20) : [];
      const res = (await quant.validate_object({
        mode: "formula",
        formula,
        ...(objectId ? { objectId } : {}),
        ...(hasRawOverride ? { rawFinancials: cappedRaw } : {}),
      })) as Record<string, unknown>;
      return {
        valid: Boolean(res.valid),
        errors: Array.isArray(res.errors) ? (res.errors as FormulaError[]) : [],
        warnings: Array.isArray(res.warnings) ? (res.warnings as FormulaWarning[]) : [],
        operators: Array.isArray(res.operators) ? res.operators.map(String) : [],
        fields: Array.isArray(res.fields) ? res.fields.map(String) : [],
      };
    },

    validateInputs: async (objectId: string): Promise<SignalInputsPreflight> => {
      const res = (await quant.validate_object({ mode: "signal_inputs", objectId })) as Record<string, unknown>;
      return {
        valid: Boolean(res.valid),
        issues: Array.isArray(res.issues) ? (res.issues as { field: string; message: string }[]) : [],
        frozen: Boolean(res.frozen),
        freezeId: typeof res.freezeId === "string" ? res.freezeId : null,
        barCount: typeof res.barCount === "number" ? res.barCount : null,
        purgeGapBars: typeof res.purgeGapBars === "number" ? res.purgeGapBars : 0,
        minRequiredBars: typeof res.minRequiredBars === "number" ? res.minRequiredBars : null,
        rollingSplitCount: typeof res.rollingSplitCount === "number" ? res.rollingSplitCount : null,
        coverage: (res.coverage && typeof res.coverage === "object" ? res.coverage : null) as SignalInputsPreflight["coverage"],
        correlationMatrix: (res.correlationMatrix && typeof res.correlationMatrix === "object" ? res.correlationMatrix : null) as CorrelationMatrix | null,
        collinearPairs: Array.isArray(res.collinearPairs) ? (res.collinearPairs as SignalInputsPreflight["collinearPairs"]) : [],
        estimatedBytes: typeof res.estimatedBytes === "number" ? res.estimatedBytes : null,
        memoryBudgetBytes: typeof res.memoryBudgetBytes === "number" ? res.memoryBudgetBytes : null,
        notice: typeof res.notice === "string" ? res.notice : null,
      };
    },

    listSignalLibrary: async (): Promise<SignalLibraryCandidate[]> => {
      const res = {items: await allPages(async cursor => {
        const page = await quant.read_library({kind: "signal", limit: 100, cursor});
        return {...page, items: page.items!};
      })};
      const rawItems = Array.isArray(res.items) ? (res.items as Record<string, unknown>[]) : [];
      const out: SignalLibraryCandidate[] = [];
      for (const item of rawItems) {
        const itemId = String(item.itemId ?? "");
        if (!itemId) continue;
        const latest = (item.latest && typeof item.latest === "object" ? item.latest : {}) as Record<string, unknown>;
        const latestVersionId = String(latest.versionId ?? item.latestVersionId ?? "");
        const latestVersion = typeof latest.version === "number" ? latest.version : typeof item.latestVersion === "number" ? item.latestVersion : 1;
        const publishedAt = Number(latest.createdAt ?? latest.publishedAt ?? item.updatedAt ?? item.createdAt ?? 0);
        const rowCount = typeof latest.rowCount === "number"
          ? latest.rowCount
          : typeof item.rowCount === "number"
            ? item.rowCount
            : undefined;
        out.push({
          itemId,
          name: String(item.name ?? itemId),
          latestVersionId,
          latestVersion,
          versions: latestVersionId
            ? [{ versionId: latestVersionId, version: latestVersion, publishedAt, rowCount }]
            : [],
        });
      }
      return out;
    },

    readLibraryItemVersions: async (itemId: string): Promise<{ versionId: string; version: number; publishedAt: number; rowCount?: number }[]> => {
      const vers = await allPages(async cursor => {
        const page = await quant.read_library({ itemId, part: "summary", cursor });
        return {...page, items: page.versions!};
      });
      return vers.map(v => ({
        versionId: String(v.versionId ?? ""),
        version: typeof v.version === "number" ? v.version : 1,
        publishedAt: typeof v.createdAt === "number" ? v.createdAt : typeof v.publishedAt === "number" ? v.publishedAt : 0,
        rowCount: typeof v.rowCount === "number" ? v.rowCount : undefined,
      })).filter(v => v.versionId);
    },

    runs: async (objectId: string): Promise<{ items: SignalRunRow[]; total: number }> => {
      const items = await lifecycle.listRunsRaw(objectId);
      return {
        items: items.map(item => normalizeSignalRunRow(item)),
        total: items.length,
      };
    },

    runSummary: async (runId: string, signal?: AbortSignal): Promise<SignalRunSummary> => {
      const raw = await lifecycle.readRunPart<Record<string, unknown>>(runId, { part: "summary" }, signal);
      return normalizeSignalRunSummary(raw);
    },

    results: async (runId: string, compareTo?: string, signal?: AbortSignal): Promise<SignalResultsBundle> => {
      const raw = await lifecycle.readRunPart<{ data?: Record<string, unknown> }>(runId, {
        part: "results",
        ...(compareTo ? { compareTo } : {}),
      }, signal);
      const data = raw.data ?? {};
      const rawWork = (data.work && typeof data.work === "object" ? data.work : null) as Record<string, unknown> | null;
      return {
        runId,
        sections: (data.sections && typeof data.sections === "object" ? data.sections : {}) as SignalSections,
        metrics: normalizeMetrics((data.metrics ?? {}) as Record<string, unknown>) ?? { rankIc: null, icir: null, longShortNet: null, turnover: null },
        warnings: normalizeWarnings(data.warnings),
        lookaheadBadge: (data.lookaheadBadge && typeof data.lookaheadBadge === "object" ? data.lookaheadBadge : null) as LookaheadBadge | null,
        work: rawWork
          ? {
              metrics: normalizeMetrics((rawWork.metrics ?? {}) as Record<string, unknown>) ?? { rankIc: null, icir: null, longShortNet: null, turnover: null },
              warnings: normalizeWarnings(rawWork.warnings),
              symbols: (rawWork.symbols && typeof rawWork.symbols === "object" ? rawWork.symbols : null) as SignalRunSummary["symbols"],
              daily: Array.isArray(rawWork.daily) ? (rawWork.daily as SignalDailyRow[]) : [],
            }
          : null,
      };
    },

    readTable: async (
      runId: string,
      table: "crossSection" | "values" | "windows" | "daily",
      opts: { date?: string; filter?: Record<string, string>; cursor?: string | null; limit?: number } = {},
    ): Promise<{ rows: Record<string, unknown>[]; total: number; nextCursor: string | null }> => {
      const page = await lifecycle.readRunTableRaw<Record<string, unknown>>(runId, table, {
        date: opts.date,
        filter: opts.filter,
        cursor: opts.cursor,
        limit: opts.limit ?? 100,
      });
      return { rows: page.rows, total: page.total, nextCursor: page.nextCursor ?? null };
    },

    startRun: (
      objectId: string,
      onProgress?: (progress: TaskProgress) => void,
      overrides?: {
        source?: string;
        depthConflictResolution?: "shrink_start_keep_preferred" | "use_deeper_free_source";
        autoFillFinancials?: boolean;
      },
    ) =>
      lifecycle.startRunTask({
        mode: "single",
        objectId,
        ...(overrides?.source ? { source: overrides.source } : {}),
        ...(overrides?.depthConflictResolution ? { depthConflictResolution: overrides.depthConflictResolution } : {}),
        ...(overrides?.autoFillFinancials ? { autoFillFinancials: true } : {}),
      }, onProgress),

    analyzeLookahead: lifecycle.analyzeLookahead,
    cancelRun: lifecycle.cancelRun,
    cancelTask: lifecycle.cancelTask,
    annotate: lifecycle.annotateRun,
    deleteRun: lifecycle.deleteRun,
    publishSnapshot: (runId: string, name?: string, note?: string, onProgress?: (progress: TaskProgress) => void) =>
      lifecycle.publishRunSnapshot(runId, name, note, null, onProgress),
    switchRef: lifecycle.switchLibraryRef,
  };
};

export type SignalApi = ReturnType<typeof signalApi>;

const SIGNAL_SETTING_LABELS: Record<string, string> = {
  holding: t("Holding"),
  delay: t("Delay"),
  groups: t("Quantiles"),
  returnClock: t("Return clock"),
  costBps: t("Trade cost"),
  borrowPct: t("Short borrow"),
  portfolioMode: t("Portfolio mode"),
  includeFunding: t("Funding rate settlement"),
  includeStampDuty: t("Exchange stamp duty"),
  enforcePriceLimits: t("Price limit locks"),
  extremes: t("Extremes"),
  scale: t("Scale"),
  neutralize: t("Neutralize"),
  filters: t("Universe filters"),
  inputs: t("Multi-factor inputs"),
  weighting: t("Weighting"),
  window: t("Rolling window"),
  minValidDays: t("Min valid periods"),
  negativeIc: t("Negative IC"),
  minCoverage: t("Min coverage"),
  postScale: t("Post-scale"),
  algorithm: t("Algorithm"),
  featureSet: t("Feature set"),
  seed: t("Seed"),
  trainBars: t("Train bars"),
  valBars: t("Validation bars"),
  testBars: t("Test bars"),
  stepBars: t("Step bars"),
  expanding: t("Expanding training window"),
};

const SIGNAL_RUN_DEFAULTS: Record<string, unknown> = {
  portfolioMode: "auto",
  includeFunding: true,
  includeStampDuty: true,
  enforcePriceLimits: true,
};

const SIGNAL_FILTER_DEFAULTS: Record<string, unknown> = {
  halted: true,
  excludeSt: true,
};

function canonicalSignalValue(v: unknown): unknown {
  if (v === undefined || v === null || v === "") return null;
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (Array.isArray(v)) return v.map(canonicalSignalValue);
  if (typeof v === "object") {
    const rec = v as Record<string, unknown>;
    return Object.fromEntries(Object.keys(rec).sort().map(k => [k, canonicalSignalValue(rec[k])]));
  }
  return v;
}

function formatSignalValue(v: unknown, key?: string): string {
  if (v == null || v === "") return "—";
  if (typeof v === "boolean") return v ? t("On") : t("Off");
  if (key === "portfolioMode") {
    return v === "long_only" ? t("Long only") : v === "long_short" ? t("Long / Short") : v === "auto" ? t("Auto") : String(v);
  }
  if (Array.isArray(v)) return t("{count} items", { count: v.length });
  if (typeof v === "object") return t("Changed");
  return String(v);
}

/** Compare current persisted/edited Signal draft against a finished run without relying on transient draft.dirty. */
export function signalDiffEntries(
  current: {
    mode: SignalMode;
    data: DataSettings;
    formula: string;
    params: Record<string, unknown>;
    run: Record<string, unknown>;
    libraryInputs: Record<string, string | null>;
    refs?: ObjectRef[];
    projectDigest?: string | null;
    codeDirty?: boolean;
  },
  finished: SignalRunSummary | null | undefined,
  runIdentity?: { projectDigest?: string | null; bindings?: [string, string][] | null } | null,
): DiffEntry[] {
  if (!finished) return [];
  const out: DiffEntry[] = [];
  const runMode = finished.settings.mode ?? finished.mode;
  if (runMode && current.mode !== runMode) {
    out.push({ label: t("Mode"), before: signalModeLabel(runMode), after: signalModeLabel(current.mode) });
  }
  if (current.mode === "formula") {
    const curFormula = current.formula.trim();
    const runFormula = (finished.settings.formula ?? finished.formula ?? "").trim();
    if (curFormula !== runFormula) {
      out.push({ label: t("Formula"), detail: t("Formula expression changed") });
    }
  }
  out.push(...dataDiffEntries(current.data, finished.settings.data));

  const normalizeRunKey = (key: string, value: unknown, peerValue: unknown): unknown => {
    if (key === "filters") {
      const hasObj = (value && typeof value === "object" && !Array.isArray(value))
        || (peerValue && typeof peerValue === "object" && !Array.isArray(peerValue));
      if (!hasObj) return value;
      return {
        ...SIGNAL_FILTER_DEFAULTS,
        ...(value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {}),
      };
    }
    if (value === undefined || value === null) {
      return Object.hasOwn(SIGNAL_RUN_DEFAULTS, key) ? SIGNAL_RUN_DEFAULTS[key] : value;
    }
    return value;
  };

  const diffMap = (
    curMap: Record<string, unknown>,
    baseMap: Record<string, unknown> | undefined,
    isRun = false,
  ) => {
    if (!baseMap) return;
    const keys = new Set([...Object.keys(curMap), ...Object.keys(baseMap)]);
    for (const key of keys) {
      if (key.startsWith("__") || key === "effective" || key === "minNames") continue;
      const rawA = isRun ? normalizeRunKey(key, curMap[key], baseMap[key]) : curMap[key];
      const rawB = isRun ? normalizeRunKey(key, baseMap[key], curMap[key]) : baseMap[key];
      const a = canonicalSignalValue(rawA);
      const b = canonicalSignalValue(rawB);
      if (JSON.stringify(a) === JSON.stringify(b)) continue;
      const label = Object.hasOwn(SIGNAL_SETTING_LABELS, key) ? SIGNAL_SETTING_LABELS[key] : key;
      if ((a && typeof a === "object") || (b && typeof b === "object")) {
        out.push({ label, detail: t("Setting changed") });
      } else {
        out.push({ label, before: formatSignalValue(b, key), after: formatSignalValue(a, key) });
      }
    }
  };
  diffMap(current.params, finished.settings.params);
  diffMap(current.run, finished.settings.run, true);
  out.push(...refDiffEntries(current.refs, current.libraryInputs, runIdentity?.bindings, finished.settings.libraryInputs));

  if (current.mode === "code") {
    const runDigest = runIdentity?.projectDigest ?? finished.projectDigest;
    if (current.codeDirty || (current.projectDigest && runDigest && current.projectDigest !== runDigest)) {
      out.push({ label: t("Code"), detail: t("Project files changed") });
    }
  }
  return out;
}

export function extractSignalMode(detail: ObjectDetail): SignalMode {
  const raw = detail.mode ?? (detail.settings as Record<string, unknown>).mode;
  if (raw === "multi_factor" || raw === "tabular_ml" || raw === "code" || raw === "formula") return raw;
  return "formula";
}

export function extractSignalRefs(detail: ObjectDetail): ObjectRef[] {
  return Array.isArray(detail.refs) ? detail.refs : [];
}
