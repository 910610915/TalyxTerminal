/* Signal Research Results view — 6 common sections + 1 conditional section (windows for multi-feature / ML):
   1. Returns & portfolio (returns)
   2. IC (ic — unique min_names=3 & predictedDays / labelledDays / validIcDays)
   3. Turnover & costs (turnover)
   4. Industry & size (industrySize)
   5. Styles & similarity (styles — Price Styles v1, correlation matrix, feature importance)
   6. Price overlay & settings (overlay — RunPrice chart.layer_chart, cross-section values table, settings snapshot)
   7. Conditional (windows — Rolling windows & baseline / multi-factor weights). */
import { ChapterBody, LegacyCalcBar, Report, useReportVisit } from "../shared/Report";
import { KeyValueTable, ReportCard, ReportFigure, SignedCell } from "../shared/ReportPrimitives";
import { FundamentalsDataNotes, StatutoryLagNoticeLine } from "../shared/FundamentalsControls";
import { t } from "../i18n";
import { useMemo, useState } from "react";
import { useProjection } from "../shared/projection";
import { allPages } from "../shared/pages";
import { TxButton, TxInput, TxKeyNumbers, TxSegmented } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { Plot } from "../chart/Plot";
import { RunPrice } from "../shared/RunPrice";
import { nf, pc, pct, sgn, toneClass } from "../shared/format";
import { CorrelationTable } from "./SignalWork";
import { signalUniverseFlags } from "./SignalSetup";
import type { DataSettings } from "../objects";
import {
  buildFeatureImportanceFigure,
  portfolioBasis,
  eventFigure,
  buildIcDecayFigure,
  buildIcFigure,
  buildQuantileFigure,
  buildTurnoverFigure,
  defaultSignalTab,
  signalModeLabel,
  signalResultTabs,
  type CrossSectionRow,
  type SignalApi,
  type SignalMode,
  type SignalResultsBundle,
  type SignalTabId,
} from "./api";
import { ALGO_LABELS, FEATURE_SETS } from "./SignalSetup";
import { intervalName } from "../DataSettings";
import { symbolEntryDisplay, type SymbolEntry } from "../objects";

const STYLE_LABELS: Record<string, string> = {
  "Beta": t("Beta (252d)"),
  "Volatility": t("Volatility (60d)"),
  "Residual volatility": t("Residual volatility (60d)"),
  "Momentum": t("Momentum (12-1)"),
  "Reversal": t("Reversal (1M)"),
  "Liquidity": t("Liquidity (20d log turnover)"),
  "Size": t.c("factor", "Size"),
};

const SIGNAL_SETTING_LABELS: Record<string, () => string> = {
  mode: () => t("Mode"),
  formula: () => t("Formula"),
  labelFormula: () => t("Label formula"),
  "data.adjustment": () => t("Prices"),
  "data.since": () => t("From"),
  "data.start": () => t("From"),
  "data.until": () => t("To"),
  "data.end": () => t("To"),
  "data.timeframe": () => t("Interval"),
  "data.symbols": () => t("Symbols"),
  "data.list": () => t("Research list"),
  "data.listId": () => t("Research list"),
  "data.index": () => t("Index"),
  "data.universe": () => t("Universe"),
  "data.candidates": () => t("Candidates"),
  "data.freezeId": () => t("Pinned snapshot"),
  "data.filingDateMode": () => t("Filing dates"),
  "data.rawFinancials": () => t("Raw financial fields"),
  "data.derivedSeries": () => t("Derived series"),
  freezeId: () => t("Pinned snapshot"),
  minNames: () => t("Min names"),
  libraryInputs: () => t("Library inputs"),
  returnClock: () => t("Return clock"),
  holding: () => t("Holding"),
  delay: () => t("Delay"),
  groups: () => t("Quantiles"),
  costBps: () => t("Trade cost"),
  borrowPct: () => t("Short borrow"),
  portfolioMode: () => t("Portfolio mode"),
  includeFunding: () => t("Funding rate settlement"),
  includeStampDuty: () => t("Exchange stamp duty"),
  enforcePriceLimits: () => t("Price limit locks"),
  extremes: () => t("Extremes"),
  scale: () => t("Scale"),
  neutralize: () => t("Neutralize"),
  "filters.halted": () => t("Exclude halted bars"),
  "filters.excludeSt": () => t("Exclude ST / *ST stocks"),
  "filters.newListingDays": () => t("Min listing age"),
  "filters.illiquidPercentile": () => t("Drop bottom liquidity"),
  inputs: () => t("Inputs"),
  weighting: () => t("Weighting"),
  window: () => t("Window"),
  minValidDays: () => t("Min valid days"),
  negativeIc: () => t("Negative IC"),
  minCoverage: () => t("Min coverage"),
  postScale: () => t("Post-scale"),
  algorithm: () => t("Algorithm"),
  featureSet: () => t("Feature set"),
  trainBars: () => t("Train bars"),
  valBars: () => t("Validation bars"),
  testBars: () => t("Test bars"),
  stepBars: () => t("Step bars"),
  expanding: () => t("Expanding training window"),
  seed: () => t("Seed"),
  "hyperparams.n_estimators": () => t("Trees"),
  "hyperparams.iterations": () => t("Iterations"),
  "hyperparams.learning_rate": () => t("Learning rate"),
  "hyperparams.num_leaves": () => t("Max leaves"),
  "hyperparams.max_depth": () => t("Max depth"),
  "hyperparams.depth": () => t("Tree depth"),
  "hyperparams.min_child_samples": () => t("Min leaf samples"),
  "hyperparams.subsample": () => t("Row subsample"),
  "hyperparams.colsample_bytree": () => t("Feature subsample"),
  "hyperparams.alpha": () => t("Regularization (alpha)"),
};

const SIGNAL_SKIP_KEYS = new Set(["data.extras", "data.byCode"]);

function formatSignalSettingValue(key: string, v: unknown): string {
  if (typeof v === "boolean") return v ? t("On") : t("Off");
  if (key === "mode") return signalModeLabel(String(v) as SignalMode);
  if (key === "data.adjustment") {
    return v === "split_dividend" ? t("Split & dividend") : v === "split" ? t("Split only") : v === "raw" ? t("Unadjusted") : String(v);
  }
  if (key === "data.filingDateMode") {
    return v === "statutory_lag" ? t("Statutory deadline when unavailable") : t("Actual filing date only");
  }
  if (key === "data.timeframe") return intervalName(String(v));
  if ((key === "data.until" || key === "data.end") && v === "latest") return t("Latest close");
  if (key === "weighting") {
    return v === "equal" ? t("Equal weight") : v === "rolling_ic" ? t("Rolling IC") : v === "rolling_icir" ? t("Rolling ICIR") : String(v);
  }
  if (key === "algorithm") return ALGO_LABELS[String(v)] ?? String(v);
  if (key === "featureSet") return FEATURE_SETS.find(item => item.value === String(v))?.label ?? String(v);
  if (key === "returnClock") return v === "next_open_to_next_open" ? t("Next open → Next open") : t("Close → Close");
  if (key === "portfolioMode") {
    return v === "long_only" ? t("Long only") : v === "long_short" ? t("Long / Short") : t("Auto");
  }
  if (key === "extremes") return v === "mad3" ? t("MAD × 3") : v === "pct1" ? t("1% / 99% winsorize") : t("None");
  if (key === "scale" || key === "postScale") return v === "zscore" ? t("Z-score") : v === "rank" ? t("Rank [0, 1]") : t("None");
  if (key === "neutralize") {
    return v === "industry" ? t("Industry") : v === "size" ? t("Size") : v === "industry+size" ? t("Industry + Size") : t("None");
  }
  if (key === "negativeIc") return v === "clip_zero" ? t("Clip to zero") : t("Flip sign");
  if (key === "costBps" && typeof v === "number") return `${v} ${t("bps")}`;
  if (key === "borrowPct" && typeof v === "number") return `${v}%`;
  if ((key === "holding" || key === "delay") && typeof v === "number") return `${v} ${t("bars")}`;
  if (key === "filters.newListingDays" && typeof v === "number") return `${v}d`;
  if (key === "filters.illiquidPercentile" && typeof v === "number") return `${Math.round(v * 100)}%`;
  if (key === "minCoverage" && typeof v === "number") return `${Math.round(v * 100)}%`;
  return String(v);
}

export function costBreakdownSubtitle(hasFunding: boolean): string {
  return hasFunding
    ? t("Positive = cost, negative = funding income")
    : t("Annualized drag on portfolio return");
}

export function flattenSignalSettings(
  settings: Record<string, unknown>,
  prefix = "",
  universeFlags?: ReturnType<typeof signalUniverseFlags>,
  effectivePortfolioMode?: string,
): [string, string][] {
  const flags = universeFlags ?? (prefix === "" ? signalUniverseFlags(settings.data as DataSettings | undefined) : undefined);
  const runRec = prefix === "" && settings.run && typeof settings.run === "object"
    ? (settings.run as Record<string, unknown>)
    : null;
  const pMode = effectivePortfolioMode ?? (runRec ? String(runRec.portfolioMode ?? "") : undefined);
  const rows: [string, string][] = [];
  for (const [k, v] of Object.entries(settings)) {
    const path = prefix ? `${prefix}.${k}` : k;
    if (v === null || v === undefined || v === "") continue;
    const stripped = path.replace(/^(run|params)\./, "");
    if (SIGNAL_SKIP_KEYS.has(stripped) || SIGNAL_SKIP_KEYS.has(path)) continue;
    if (flags) {
      if (stripped === "includeFunding" && !flags.hasPerp) continue;
      if (stripped === "includeStampDuty" && !flags.hasStampDutyMarket) continue;
      if (stripped === "enforcePriceLimits" && !flags.hasPriceLimitMarket) continue;
      if (stripped === "filters.excludeSt" && !flags.hasCn) continue;
      if (stripped === "borrowPct" && (pMode === "long_only" || flags.isPurePerp)) continue;
      if (stripped === "data.adjustment" && flags.isPureCryptoOrFx) continue;
    } else if (stripped === "borrowPct" && pMode === "long_only") {
      continue;
    }
    if (stripped === "data.start" && settings.since !== undefined && settings.since !== "") continue;
    if (stripped === "data.end" && settings.until !== undefined && settings.until !== "") continue;
    if (stripped === "data.listId" && settings.list !== undefined && settings.list !== "") continue;
    const label = SIGNAL_SETTING_LABELS[stripped]?.() ?? SIGNAL_SETTING_LABELS[k]?.() ?? stripped;
    if (Array.isArray(v)) {
      if (stripped === "data.symbols" || stripped === "data.candidates") {
        if (v.length === 0) {
          rows.push([label, t("None")]);
        } else if (v.length <= 3) {
          const shown = v.map(item => (typeof item === "string" || (typeof item === "object" && item !== null)
            ? symbolEntryDisplay(item as SymbolEntry)
            : String(item)));
          rows.push([label, shown.join(", ")]);
        } else {
          rows.push([label, t("{count} symbols", { count: v.length })]);
        }
      } else {
        rows.push([label, v.length === 0 ? t("None") : t("{count} items", { count: v.length })]);
      }
    } else if (typeof v === "object") {
      if (stripped === "data.index") {
        const rec = v as Record<string, unknown>;
        const inst = rec.instrument as Record<string, unknown> | undefined;
        const name = String(inst?.displaySymbol ?? inst?.symbol ?? rec.symbol ?? "");
        const at = rec.at ? ` (${String(rec.at)})` : "";
        if (name) rows.push([label, `${name}${at}`]);
      } else if (stripped === "data.candidates") {
        const rec = v as Record<string, unknown>;
        if (rec.index && typeof rec.index === "object") {
          const idxRec = rec.index as Record<string, unknown>;
          const inst = idxRec.instrument as Record<string, unknown> | undefined;
          const name = String(inst?.displaySymbol ?? inst?.symbol ?? idxRec.symbol ?? "");
          if (name) rows.push([label, name]);
        } else if (Array.isArray(rec.symbols)) {
          const syms = rec.symbols;
          const text = syms.length === 0
            ? t("None")
            : syms.length <= 3
              ? syms.map(item => (typeof item === "string" || (typeof item === "object" && item !== null)
                ? symbolEntryDisplay(item as SymbolEntry)
                : String(item))).join(", ")
              : t("{count} symbols", { count: syms.length });
          rows.push([label, text]);
        } else if (typeof rec.list === "string" && rec.list) {
          rows.push([label, rec.list]);
        } else if (typeof rec.listId === "string" && rec.listId) {
          rows.push([label, rec.listId]);
        }
      } else if (stripped === "libraryInputs") {
        const entries = Object.entries(v as Record<string, unknown>).filter(([, val]) => Boolean(val));
        if (entries.length) rows.push([label, t("{count} items", { count: entries.length })]);
      } else {
        rows.push(...flattenSignalSettings(v as Record<string, unknown>, path, flags, pMode));
      }
    } else {
      rows.push([label, formatSignalSettingValue(stripped, v)]);
    }
  }
  return rows;
}

export function SignalResults({
  sapi,
  bundle,
  compareBundle,
  compareRunId,
  compareNumber,
  activeTab,
  onTab,
  legacyCalc,
  onRerun,
  rerunning,
}: {
  sapi: SignalApi;
  bundle: SignalResultsBundle;
  compareBundle: SignalResultsBundle | null;
  compareRunId?: string;
  compareNumber?: number;
  activeTab: SignalTabId;
  onTab(tab: SignalTabId): void;
  legacyCalc?: boolean;
  onRerun?(): void;
  rerunning?: boolean;
}) {
  const runUniverseFlags = useMemo(() => {
    const overlayData = bundle.sections.overlay?.settings?.data as DataSettings | undefined;
    const overlayMarkets = bundle.sections.overlay?.markets;
    if (Array.isArray(overlayMarkets) && overlayMarkets.length > 0) {
      return signalUniverseFlags(overlayData, overlayMarkets);
    }
    const workInstruments = bundle.work?.symbols?.instruments;
    if (Array.isArray(workInstruments) && workInstruments.length > 0) {
      return signalUniverseFlags({ symbols: workInstruments as never });
    }
    return signalUniverseFlags(overlayData);
  }, [bundle.sections.overlay?.markets, bundle.sections.overlay?.settings, bundle.work?.symbols?.instruments]);
  const tabs = useMemo(
    () => signalResultTabs(bundle.sections, { hasEquity: runUniverseFlags.hasEquity }),
    [bundle.sections, runUniverseFlags.hasEquity],
  );
  const tab: SignalTabId = tabs.some(item => item.value === activeTab) ? activeTab : defaultSignalTab(bundle);

  const [icChartKind, setIcChartKind] = useState<"cumulative" | "daily">("cumulative");
  const [csFilter, setCsFilter] = useState("");
  const [csDate, setCsDate] = useState("");
  const [requestedDate, setRequestedDate] = useState("");
  const observed = requestedDate || bundle.sections.overlay?.latestDate;
  const overlay = useReportVisit();
  const history = useProjection(overlay.visited && observed ? JSON.stringify([bundle.runId, observed]) : "",
    async signal => allPages<CrossSectionRow>(async cursor => {
      signal.throwIfAborted();
      const page = await sapi.readTable(bundle.runId, "crossSection", {
        filter: {date: observed!}, cursor, limit: 500,
      });
      return {...page, items: page.rows.map(row => ({
        date: String(row.date), symbol: String(row.symbol), instrument: String(row.instrument ?? ""),
        value: Number(row.value), availableAt: typeof row.availableAt === "string" ? row.availableAt : undefined,
        forwardReturn: typeof row.forwardReturn === "number" ? row.forwardReturn : null,
      }))};
    }));
  const { returns: retTab, ic: icTab, turnover: toTab, industrySize: indTab, styles: styleTab, overlay: ovTab, windows: winTab } = bundle.sections;

  const quantileFig = useMemo(
    () => buildQuantileFigure(retTab, compareBundle?.sections.returns, compareNumber),
    [retTab, compareBundle?.sections.returns, compareNumber],
  );
  const icFig = useMemo(() => buildIcFigure(icTab, icChartKind), [icTab, icChartKind]);
  const icDecayFig = useMemo(() => buildIcDecayFigure(icTab), [icTab]);
  const turnoverFig = useMemo(() => buildTurnoverFigure(toTab), [toTab]);
  const featImpFig = useMemo(() => buildFeatureImportanceFigure(styleTab?.featureImportance), [styleTab?.featureImportance]);

  const displayedCrossSection = useMemo(() => {
    const base = history.value ?? [];
    const q = csFilter.trim().toLowerCase();
    return q ? base.filter(row => row.symbol.toLowerCase().includes(q) || row.instrument?.toLowerCase().includes(q)) : base;
  }, [history.value, csFilter]);

  return (
    <Report
      key={bundle.runId}
      items={tabs}
      section={tab}
      onSection={onTab}
      label={t("Signal result tabs")}
      header={legacyCalc ? <LegacyCalcBar onRerun={onRerun} rerunning={rerunning} /> : undefined}
    >
      <ChapterBody items={tabs} content={{
        returns: retTab && (() => {
          const isLongOnly = retTab.effectivePortfolioMode === "long_only";
          const isShortSample = Boolean(retTab.shortSample ?? bundle.metrics.shortSample);
          const returnDays = retTab.returnDays ?? bundle.metrics.returnDays;
          const cb = retTab.costBreakdown;
          const costRows: [string, string][] = [];
          if (cb?.tradingCost != null) costRows.push([t("Trading cost"), pc(cb.tradingCost, 2)]);
          if (cb?.borrowCost != null && ((!isLongOnly && !runUniverseFlags.isPurePerp) || Math.abs(cb.borrowCost) > 1e-9)) {
            costRows.push([t("Short borrow"), pc(cb.borrowCost, 2)]);
          }
          if (cb?.fundingCost != null && Math.abs(cb.fundingCost) > 1e-9) {
            const fundingLabel = cb.fundingCost < 0 ? t("Funding rate (net income)") : t("Funding rate (net cost)");
            costRows.push([fundingLabel, pc(cb.fundingCost, 2)]);
          }
          if (cb?.stampDutyCost != null && Math.abs(cb.stampDutyCost) > 1e-9) {
            costRows.push([t("Stamp duty"), pc(cb.stampDutyCost, 2)]);
          }
          return (
            <>
              {isLongOnly ? (
                <TxKeyNumbers
                  columns={4}
                  items={[
                    { label: t("Top group net"), value: retTab.topGroupNetAnnualized != null ? pc(retTab.topGroupNetAnnualized, 2) : "—", unit: t("a year"), tone: retTab.topGroupNetAnnualized == null ? undefined : retTab.topGroupNetAnnualized >= 0 ? "up" : "down" },
                    { label: t("Excess return"), value: retTab.excessReturnAnnualized != null ? pc(retTab.excessReturnAnnualized, 2) : "—", unit: t("vs equal-weight"), tone: retTab.excessReturnAnnualized == null ? undefined : retTab.excessReturnAnnualized >= 0 ? "up" : "down" },
                    { label: t("Information ratio"), value: retTab.informationRatio != null ? nf(retTab.informationRatio, 2) : "—" },
                    { label: t("Top group Sharpe"), value: retTab.topGroupSharpe != null ? nf(retTab.topGroupSharpe, 2) : "—" },
                  ]}
                />
              ) : (
                <TxKeyNumbers
                  columns={4}
                  items={[
                    { label: t("Long-short net"), value: retTab.longShortNetAnnualized != null ? pc(retTab.longShortNetAnnualized, 2) : "—", unit: t("a year"), tone: retTab.longShortNetAnnualized == null ? undefined : retTab.longShortNetAnnualized >= 0 ? "up" : "down" },
                    { label: t("Long-short gross"), value: retTab.longShortGrossAnnualized != null ? pc(retTab.longShortGrossAnnualized, 2) : "—", unit: t("a year") },
                    { label: t("Sharpe"), value: retTab.sharpe != null ? nf(retTab.sharpe, 2) : "—" },
                    { label: t("Max drawdown"), value: retTab.maxDrawdown != null ? pc(retTab.maxDrawdown, 1) : "—" },
                  ]}
                />
              )}
              {isLongOnly && (
                <p className="fx-t3 sg-inline-note">
                  {retTab.shortRestrictedMarket
                    ? t("Short-restricted market · theoretical long-short net {val} shown for reference only", {
                        val: retTab.longShortNetAnnualized != null ? pc(retTab.longShortNetAnnualized, 2) : "—",
                      })
                    : t("Theoretical long-short net {val} shown for reference", {
                        val: retTab.longShortNetAnnualized != null ? pc(retTab.longShortNetAnnualized, 2) : "—",
                      })}
                </p>
              )}
              <StatutoryLagNoticeLine notice={retTab.fundamentalsNotice} />
              {isShortSample && (
                <p className="fx-t3 sg-inline-note" role="status">
                  {returnDays != null
                    ? t("Short sample ({days} days < 60): annualized metrics are less stable.", { days: returnDays })
                    : t("Short sample (< 60 days): annualized metrics are less stable.")}
                </p>
              )}
              {retTab.fundingMarkFallbackNotice && (
                <p className="fx-t3 sg-inline-note" role="status">{retTab.fundingMarkFallbackNotice}</p>
              )}
              {retTab.premiumDerivedNotice && (
                <p className="fx-t3 sg-inline-note" role="status">{retTab.premiumDerivedNotice}</p>
              )}
              <ReportCard
                className="sg-card"
                bodyClassName="sg-card-pad"
                title={isLongOnly ? t("Top group, benchmark & quantile returns") : t("Quantile & long-short cumulative returns")}
                sub={portfolioBasis(retTab)}
              >
                <ReportFigure figure={quantileFig} size="l" ariaLabel={t("Quantile cumulative returns")} empty={t("No quantile return series available.")} />
              </ReportCard>
              {costRows.length > 0 && (
                <ReportCard
                  className="sg-card"
                  bodyClassName="sg-card-pad"
                  title={t("Annualized cost breakdown")}
                  sub={costBreakdownSubtitle(Boolean(cb?.fundingCost != null && Math.abs(cb.fundingCost) > 1e-9))}
                >
                  <KeyValueTable rows={costRows} />
                </ReportCard>
              )}
              {retTab.diagnostics && <>
                <ReportCard className="sg-card" bodyClassName="fx-rtable sg-card-pad" title={t("Forward returns by score group")} sub={t("Fixed holding period · before costs")}>
                  <table className="fx-g">
                    <thead><tr><th className="l">{t("Group")}</th><th>{t("Mean return")}</th><th>{t("Periods")}</th></tr></thead>
                    <tbody>
                      {retTab.diagnostics.forward.map(row => <tr key={row.group}>
                        <td className="l">{row.group}</td><td>{row.mean == null ? "—" : pc(row.mean, 2)}</td><td>{row.observations}</td>
                      </tr>)}
                      <tr><td className="l">{t("Highest minus lowest")}</td>
                        <td>{retTab.diagnostics.spread == null ? "—" : pc(retTab.diagnostics.spread, 2)}</td>
                        <td>{retTab.diagnostics.pairedSpreads}</td></tr>
                    </tbody>
                  </table>
                </ReportCard>
                <ReportCard className="sg-card" bodyClassName="sg-card-pad" title={t("Event study")} sub={t("5 bars before to 20 bars after the signal close")}>
                  <ReportFigure figure={eventFigure(retTab.diagnostics)} size="m" ariaLabel={t("Event study")} empty={t("No quantile return series available.")} />
                </ReportCard>
              </>}
              {retTab.annual?.length > 0 && (
                <ReportCard
                  className="sg-card"
                  bodyClassName="fx-rtable sg-card-pad"
                  title={t("By year")}
                  sub={isLongOnly ? t("Annual Rank IC, top group net and excess return") : t("Annual Rank IC and long-short net return")}
                >
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Year")}</th>
                        <th>{t("Rank IC")}</th>
                        {isLongOnly && <th>{t("Top group net")}</th>}
                        {isLongOnly && <th>{t("Excess return")}</th>}
                        <th>{t("Long-short net")}</th>
                        <th>{t("Newey-West t")}</th>
                        <th>{t("Valid periods")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {retTab.annual.map(row => {
                        const nwT = row.t ?? row.sharpe;
                        const days = row.days ?? row.validDays;
                        return (
                          <tr key={row.year}>
                            <td className="l">{row.year}</td>
                            <SignedCell value={row.rankIc} format={v => sgn(v, 4)} />
                            {isLongOnly && <SignedCell value={row.topGroupNet ?? null} format={v => pc(v, 2)} />}
                            {isLongOnly && <SignedCell value={row.excessReturn ?? null} format={v => pc(v, 2)} />}
                            <SignedCell value={row.longShortNet} format={v => pc(v, 2)} />
                            <td>{nwT != null ? nf(nwT, 2) : "—"}</td>
                            <td>{days != null ? String(days) : "—"}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </ReportCard>
              )}
            </>
          );
        })(),
        ic: icTab && (
          <>
            <TxKeyNumbers
              columns={4}
              items={[
                { label: t("Mean Rank IC"), value: icTab.rankIc != null ? sgn(icTab.rankIc, 4) : "—", tone: icTab.rankIc == null ? undefined : icTab.rankIc >= 0 ? "up" : "down" },
                { label: "ICIR", value: icTab.icir != null ? nf(icTab.icir, 2) : "—" },
                { label: t("Newey-West t"), value: icTab.neweyWestT != null ? nf(icTab.neweyWestT, 2) : "—" },
                { label: t("IC > 0 rate"), value: icTab.icPositiveRate != null ? pct(icTab.icPositiveRate, 1) : "—" },
              ]}
            />
            <ReportCard
              className="sg-card"
              bodyClassName="sg-card-pad"
              title={t("IC day counts")}
              sub={t("Chart and table both require at least {n} instruments per period", { n: icTab.minNames ?? 3 })}
            >
              <KeyValueTable
                rows={[
                  [t("Predicted periods"), icTab.predictedDays],
                  [t("Labelled periods"), icTab.labelledDays],
                  ...(icTab.pairedPeriods != null ? [[t("Paired periods"), icTab.pairedPeriods] as [string, number]] : []),
                  [t("Valid IC periods"), icTab.validIcDays],
                  [t("Constant-prediction days"), icTab.constantPredictionDays],
                ]}
              />
              {icTab.constantDayNotice && <p className="fx-t3 sg-inline-note">{icTab.constantDayNotice}</p>}
            </ReportCard>
            <ReportCard
              className="sg-card"
              bodyClassName="sg-card-pad"
              title={icChartKind === "daily" ? t("Rank IC by period") : t("Cumulative Rank IC")}
              actions={
                <TxSegmented
                  size="sm"
                  label={t("IC series")}
                  value={icChartKind}
                  onChange={v => setIcChartKind(v as "cumulative" | "daily")}
                  options={[{ value: "cumulative", label: t("Cumulative") }, { value: "daily", label: t("By period") }]}
                />
              }
            >
              <ReportFigure figure={icFig} size="m" ariaLabel={t("Rank IC series")} empty={t("No daily IC data.")} />
            </ReportCard>
            <ReportCard className="sg-card" bodyClassName="sg-card-pad" title={t("IC decay across holding periods")}>
              <ReportFigure figure={icDecayFig} size="s" ariaLabel={t("IC decay")} empty={t("Not enough bars for IC decay.")} />
            </ReportCard>
            {icTab.monthly?.length > 0 && (
              <section className="sg-card">
                <TxRegionHead title={t("Monthly Rank IC")} />
                <div className="fx-rtable sg-card-pad">
                  <table className="fx-g">
                    <thead><tr><th className="l">{t("Month")}</th><th>{t("Mean Rank IC")}</th></tr></thead>
                    <tbody>
                      {icTab.monthly.slice(-36).reverse().map(row => (
                        <tr key={`${row.year}-${row.month}`}>
                          <td className="l">{`${row.year}-${String(row.month).padStart(2, "0")}`}</td>
                          <td className={toneClass(row.rankIc)}>{sgn(row.rankIc, 4)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        ),
        turnover: toTab && (
          <>
            <TxKeyNumbers
              columns={4}
              items={[
                { label: t("Annualized turnover"), value: toTab.annualizedTurnover != null ? pct(toTab.annualizedTurnover, 0) : "—" },
                { label: t("Mean daily turnover"), value: toTab.meanDailyTurnover != null ? pct(toTab.meanDailyTurnover, 2) : "—" },
                { label: t("Break-even cost"), value: toTab.breakEvenBps != null ? `${nf(toTab.breakEvenBps, 1)} bps` : "—" },
                {
                  label: t("Assumed cost"),
                  value: `${nf(toTab.costBps, 1)} bps`,
                  unit: toTab.borrowPct
                    && toTab.effectivePortfolioMode !== "long_only"
                    && !runUniverseFlags.isPurePerp
                    && !(toTab.fundingCost != null && Math.abs(toTab.fundingCost) > 1e-9 && (toTab.borrowCost == null || Math.abs(toTab.borrowCost) <= 1e-9))
                    ? t("+ {borrow}% borrow", { borrow: nf(toTab.borrowPct, 1) })
                    : undefined,
                },
              ]}
            />
            {(toTab.tradingCost != null || toTab.borrowCost != null || toTab.fundingCost != null || toTab.stampDutyCost != null) && (
              <ReportCard
                className="sg-card"
                bodyClassName="sg-card-pad"
                title={t("Annualized cost breakdown")}
                sub={costBreakdownSubtitle(Boolean(toTab.fundingCost != null && Math.abs(toTab.fundingCost) > 1e-9))}
              >
                <KeyValueTable
                  rows={[
                    ...(toTab.tradingCost != null ? [[t("Trading cost"), pc(toTab.tradingCost, 2)] as [string, string]] : []),
                    ...(toTab.borrowCost != null && ((toTab.effectivePortfolioMode !== "long_only" && !runUniverseFlags.isPurePerp) || Math.abs(toTab.borrowCost) > 1e-9)
                      ? [[t("Short borrow"), pc(toTab.borrowCost, 2)] as [string, string]]
                      : []),
                    ...(toTab.fundingCost != null && Math.abs(toTab.fundingCost) > 1e-9
                      ? [[toTab.fundingCost < 0 ? t("Funding rate (net income)") : t("Funding rate (net cost)"), pc(toTab.fundingCost, 2)] as [string, string]]
                      : []),
                    ...(toTab.stampDutyCost != null && Math.abs(toTab.stampDutyCost) > 1e-9
                      ? [[t("Stamp duty"), pc(toTab.stampDutyCost, 2)] as [string, string]]
                      : []),
                  ]}
                />
              </ReportCard>
            )}
            <ReportCard className="sg-card" bodyClassName="sg-card-pad" title={t("Gross traded value / portfolio equity")}>
              <ReportFigure figure={turnoverFig} size="m" ariaLabel={t("Turnover by period")} empty={t("No turnover series available.")} />
            </ReportCard>
          </>
        ),
        industrySize: indTab && (
          <div className="sg-grid2">
            <section className="sg-card">
              <TxRegionHead title={t("By industry")} />
              <div className="fx-rtable sg-card-pad">
                {indTab.byIndustry?.length ? (
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Industry")}</th>
                        <th>{t("Rank IC")}</th>
                        <th>{t("Valid periods")}</th>
                        <th>{t("Mean names")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {indTab.byIndustry.map(row => (
                        <tr key={row.industry}>
                          <td className="l">{row.industry}</td>
                          <td className={toneClass(row.rankIc)}>{row.rankIc != null ? sgn(row.rankIc, 4) : "—"}</td>
                          <td>{row.validDays}</td>
                          <td>{row.meanNames != null ? nf(row.meanNames, 1) : "—"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p className="fx-empty">{t("No industry metadata available for this universe.")}</p>
                )}
              </div>
            </section>

            <section className="sg-card">
              <TxRegionHead
                title={t("By size bucket")}
                sub={indTab.sizeIsProxy ? t("Using dollar volume as size proxy") : undefined}
              />
              <div className="fx-rtable sg-card-pad">
                {indTab.bySize?.length ? (
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Bucket")}</th>
                        <th>{t("Rank IC")}</th>
                        <th>{t("Valid periods")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {indTab.bySize.map(row => (
                        <tr key={row.bucket}>
                          <td className="l">{row.bucket}</td>
                          <td className={toneClass(row.rankIc)}>{row.rankIc != null ? sgn(row.rankIc, 4) : "—"}</td>
                          <td>{row.validDays}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p className="fx-empty">{t("No size breakdown available.")}</p>
                )}
              </div>
            </section>
          </div>
        ),
        styles: styleTab && (
          <>
            <section className="sg-card">
              <TxRegionHead title={t("Style exposures")} sub={styleTab.version || "Price Styles v1"} />
              <div className="fx-rtable sg-card-pad">
                {styleTab.exposures?.length ? (
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Style")}</th>
                        <th>{t("Mean rank corr")}</th>
                        <th>{t("Valid periods")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {styleTab.exposures.map(row => (
                        <tr key={row.style}>
                          <td className="l">{row.style === "Size" && indTab?.sizeIsProxy ? t("Turnover proxy") : STYLE_LABELS[row.style] ?? row.style}</td>
                          <td className={toneClass(row.exposure)}>{row.exposure != null ? sgn(row.exposure, 3) : "—"}</td>
                          <td>{row.validDays}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p className="fx-empty">{t("Not enough cross-sectional bars for style exposures.")}</p>
                )}
              </div>
            </section>

            {styleTab.correlationMatrix && (
              <CorrelationTable matrix={styleTab.correlationMatrix} title={t("Upstream factor correlation")} />
            )}

            {styleTab.featureImportance && styleTab.featureImportance.length > 0 && (
              <section className="sg-card">
                <TxRegionHead title={t("Feature importance")} sub={t("Top {count} features", { count: Math.min(20, styleTab.featureImportance.length) })} />
                <div className="sg-card-pad">
                  {featImpFig && (
                    <div className="fx-rch" data-size="m">
                      <Plot figure={featImpFig} ariaLabel={t("Feature importance")} />
                    </div>
                  )}
                  <div className="fx-rtable">
                    <table className="fx-g">
                      <thead>
                        <tr>
                          <th className="l">{t("Feature")}</th>
                          <th>{t("Importance")}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {styleTab.featureImportance.slice(0, 30).map(row => (
                          <tr key={row.feature}>
                            <td className="l fx-num">{row.feature}</td>
                            <td>{pct(row.importance, 2)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </section>
            )}
          </>
        ),
        overlay: (
          <>
            <section ref={overlay.ref} className="sg-card sg-overlay-chart">
              <TxRegionHead title={t("Price overlay")} sub={t("Signal series overlaid on Market price chart")} />
              <div className="sg-overlay-body">
                {overlay.visited && <RunPrice runId={bundle.runId} compareTo={compareRunId} />}
              </div>
            </section>

            <section className="sg-card">
              <TxRegionHead
                title={t("Cross-section values")}
                sub={ovTab?.latestDate ? t("Latest: {date}", { date: ovTab.latestDate }) : undefined}
              />
              <div className="sg-cs-tools">
                <TxInput
                  className="sg-cs-filter"
                  aria-label={t("Filter symbol")}
                  placeholder={t("Filter symbol")}
                  value={csFilter}
                  onChange={event => setCsFilter(event.target.value)}
                />
                <TxInput
                  className="sg-cs-date"
                  aria-label={t("Observation date or UTC timestamp")}
                  placeholder={ovTab?.latestDate ?? "YYYY-MM-DD"}
                  value={csDate}
                  onChange={event => setCsDate(event.target.value)}
                />
                <TxButton size="sm" className="sg-cs-load" disabled={history.busy} onClick={() => setRequestedDate(csDate.trim())}>
                  {history.busy ? t("Loading…") : t("Load date")}
                </TxButton>
              </div>
              <div className="fx-rtable sg-card-pad sg-cs-table-wrap">
                {history.error && <p className="fx-attn" role="alert">{history.error}</p>}
                {displayedCrossSection.length ? (
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Date")}</th>
                        <th className="l">{t("Symbol")}</th>
                        <th>{t("Available at")}</th>
                        <th>{t("Signal value")}</th>
                        <th>{t("Forward return")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {displayedCrossSection.map((row, idx) => (
                        <tr key={`${row.date}-${row.symbol}-${idx}`}>
                          <td className="l fx-t3">{row.date}</td>
                          <td className="l fx-num" title={row.instrument}>{row.symbol}</td>
                          <td>{row.availableAt ?? "—"}</td>
                          <td>{nf(row.value, 4)}</td>
                          <td className={toneClass(row.forwardReturn)}>{row.forwardReturn != null ? pc(row.forwardReturn, 2) : "—"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  !history.busy && !history.error && <p className="fx-empty">{t("No cross-section values for this date.")}</p>
                )}
              </div>
            </section>

            {ovTab?.settings && (
              <ReportCard className="sg-card" bodyClassName="sg-card-pad" title={t("Settings snapshot")}>
                <KeyValueTable
                  valueAlign="left"
                  rows={flattenSignalSettings(ovTab.settings, "", runUniverseFlags, retTab?.effectivePortfolioMode).map(([k, v]) => [k, <span className="fx-num">{v}</span>])}
                />
                <FundamentalsDataNotes meta={ovTab.fundamentalsMeta} />
              </ReportCard>
            )}
          </>
        ),
        windows: winTab && (
          <>
            {(winTab.modelRankIc != null || winTab.baselineRankIc != null) && (
              <TxKeyNumbers
                columns={3}
                items={[
                  { label: t("Model Rank IC"), value: winTab.modelRankIc != null ? sgn(winTab.modelRankIc, 4) : "—" },
                  { label: t("Ridge baseline Rank IC"), value: winTab.baselineRankIc != null ? sgn(winTab.baselineRankIc, 4) : "—" },
                  {
                    label: t("Over baseline"),
                    value: winTab.modelRankIc != null && winTab.baselineRankIc != null ? sgn(winTab.modelRankIc - winTab.baselineRankIc, 4) : "—",
                    tone: winTab.modelRankIc != null && winTab.baselineRankIc != null
                      ? (winTab.modelRankIc >= winTab.baselineRankIc ? "up" : "down")
                      : undefined,
                  },
                ]}
              />
            )}

            {winTab.windows && winTab.windows.length > 0 && (
              <section className="sg-card">
                <TxRegionHead title={t("Rolling train / val / test windows")} sub={winTab.missingPeriods == null ? undefined : t("{count} periods without predictions", {count: winTab.missingPeriods})} />
                <div className="fx-rtable sg-card-pad">
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">#</th>
                        <th className="l">{t("Train")}</th>
                        <th className="l">{t("Validation")}</th>
                        <th className="l">{t("Test")}</th>
                        <th>{t("Train samples")}</th>
                        <th className="l">{t("Effective predictions")}</th>
                        <th>{t("Scored samples")}</th>
                        <th>{t("Rank IC")}</th>
                        <th>{t("Baseline IC")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {winTab.windows.map(w => (
                        <tr key={w.window}>
                          <td className="l">{w.window}</td>
                          <td className="l fx-t3">{`${w.trainStart} – ${w.trainEnd}`}</td>
                          <td className="l fx-t3">{w.valStart && w.valEnd ? `${w.valStart} – ${w.valEnd}` : "—"}</td>
                          <td className="l">{`${w.testStart} – ${w.testEnd}`}</td>
                          <td>{w.trainSamples}</td>
                          <td className="l">{w.skipped ?? (w.effectiveStart ? w.effectiveStart + " – " + w.effectiveEnd : "—")}</td>
                          <td>{w.predictionSamples ?? "—"}</td>
                          <td className={toneClass(w.rankIc)}>{w.rankIc != null ? sgn(w.rankIc, 4) : "—"}</td>
                          <td className={toneClass(w.baselineRankIc)}>{w.baselineRankIc != null ? sgn(w.baselineRankIc, 4) : "—"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}

            {winTab.factorWeights?.periods && (
              <section className="sg-card">
                <TxRegionHead title={t("Weight history")} />
                <div className="fx-rtable sg-card-pad sg-cs-table-wrap"><table className="fx-g">
                  <thead><tr><th className="l">{t("Date")}</th><th>{t("Scored samples")}</th>
                    {winTab.factorWeights.names.map(name => <th key={name}>{name}</th>)}</tr></thead>
                  <tbody>{winTab.factorWeights.periods.map(row => <tr key={row.date}>
                    <td className="l">{row.date}</td><td>{row.count}</td>
                    {row.weights.map((weight, i) => <td key={i}>{weight == null ? "—" : pc(weight, 2)}</td>)}
                  </tr>)}</tbody>
                </table></div>
              </section>
            )}
            {winTab.factorWeights && winTab.factorWeights.names.length > 0 && (
              <section className="sg-card">
                <TxRegionHead
                  title={t("Multi-factor weights")}
                  sub={winTab.factorWeights.lagBars != null ? t("Strict IC lag: {bars} bars", { bars: winTab.factorWeights.lagBars }) : undefined}
                />
                <div className="fx-rtable sg-card-pad">
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Factor")}</th>
                        <th>{t("Latest weight")}</th>
                        <th>{t("Mean weight")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {winTab.factorWeights.names.map(name => {
                        const latest = winTab.factorWeights!.latest[name];
                        const mean = winTab.factorWeights!.mean[name];
                        return (
                          <tr key={name}>
                            <td className="l">{name}</td>
                            <td>{latest != null ? pct(latest, 1) : "—"}</td>
                            <td>{mean != null ? pct(mean, 1) : "—"}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        ),
      }} />
    </Report>
  );
}
