/* Signal Research Results view — 6 common sections + 1 conditional section (windows for multi-feature / ML):
   1. Returns & portfolio (returns)
   2. IC (ic — unique min_names=3 & predictedDays / labelledDays / validIcDays)
   3. Turnover & costs (turnover)
   4. Industry & size (industrySize)
   5. Styles & similarity (styles — Price Styles v1, correlation matrix, feature importance)
   6. Price overlay & settings (overlay — RunPrice chart.layer_chart, cross-section values table, settings snapshot)
   7. Conditional (windows — Rolling windows & baseline / multi-factor weights). */
import { ChapterBody, Report, useReportVisit } from "../shared/Report";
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
import {
  buildFeatureImportanceFigure,
  portfolioBasis,
  eventFigure,
  buildIcDecayFigure,
  buildIcFigure,
  buildQuantileFigure,
  buildTurnoverFigure,
  defaultSignalTab,
  signalResultTabs,
  type CrossSectionRow,
  type SignalApi,
  type SignalResultsBundle,
  type SignalTabId,
} from "./api";

const STYLE_LABELS: Record<string, string> = {
  "Beta": t("Beta (252d)"),
  "Volatility": t("Volatility (60d)"),
  "Residual volatility": t("Residual volatility (60d)"),
  "Momentum": t("Momentum (12-1)"),
  "Reversal": t("Reversal (1M)"),
  "Liquidity": t("Liquidity (20d log turnover)"),
  "Size": t.c("factor", "Size"),
};

function flattenSettings(settings: Record<string, unknown>, prefix = ""): [string, string][] {
  const rows: [string, string][] = [];
  for (const [k, v] of Object.entries(settings)) {
    const label = prefix ? `${prefix}.${k}` : k;
    if (v === null || v === undefined || v === "") continue;
    if (Array.isArray(v)) {
      rows.push([label, v.length === 0 ? t("none") : `${v.length} items`]);
    } else if (typeof v === "object") {
      rows.push(...flattenSettings(v as Record<string, unknown>, label));
    } else {
      rows.push([label, String(v)]);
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
}: {
  sapi: SignalApi;
  bundle: SignalResultsBundle;
  compareBundle: SignalResultsBundle | null;
  compareRunId?: string;
  compareNumber?: number;
  activeTab: SignalTabId;
  onTab(tab: SignalTabId): void;
}) {
  const tabs = useMemo(() => signalResultTabs(bundle.sections), [bundle.sections]);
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
    <Report key={bundle.runId} items={tabs} section={tab} onSection={onTab} label={t("Signal result tabs")}>
      <ChapterBody items={tabs} content={{
        returns: retTab && (
          <>
            <TxKeyNumbers
              columns={4}
              items={[
                { label: t("Long-short net"), value: retTab.longShortNetAnnualized != null ? pc(retTab.longShortNetAnnualized, 2) : "—", unit: t("a year"), tone: retTab.longShortNetAnnualized == null ? undefined : retTab.longShortNetAnnualized >= 0 ? "up" : "down" },
                { label: t("Long-short gross"), value: retTab.longShortGrossAnnualized != null ? pc(retTab.longShortGrossAnnualized, 2) : "—", unit: t("a year") },
                { label: t("Sharpe"), value: retTab.sharpe != null ? nf(retTab.sharpe, 2) : "—" },
                { label: t("Max drawdown"), value: retTab.maxDrawdown != null ? pc(retTab.maxDrawdown, 1) : "—" },
              ]}
            />
            <section className="sg-card">
              <TxRegionHead title={t("Quantile & long-short cumulative returns")} sub={portfolioBasis(retTab)} />
              <div className="sg-card-pad">
                {quantileFig ? (
                  <div className="fx-rch" data-size="l"><Plot figure={quantileFig} ariaLabel={t("Quantile cumulative returns")} /></div>
                ) : (
                  <p className="fx-why" role="status">{t("No quantile return series available.")}</p>
                )}
              </div>
            </section>
            {retTab.diagnostics && <>
              <section className="sg-card">
                <TxRegionHead title={t("Forward returns by score group")} sub={t("Fixed holding period · before costs")} />
                <div className="fx-rtable sg-card-pad">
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
                </div>
              </section>
              <section className="sg-card">
                <TxRegionHead title={t("Event study")} sub={t("5 bars before to 20 bars after the signal close")} />
                <div className="fx-rch sg-card-pad" data-size="m">
                  <Plot figure={eventFigure(retTab.diagnostics)} ariaLabel={t("Event study")} />
                </div>
              </section>
            </>}
            {retTab.annual?.length > 0 && (
              <section className="sg-card">
                <TxRegionHead title={t("By year")} sub={t("Annual Rank IC and long-short net return")} />
                <div className="fx-rtable sg-card-pad">
                  <table className="fx-g">
                    <thead>
                      <tr>
                        <th className="l">{t("Year")}</th>
                        <th>{t("Rank IC")}</th>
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
                            <td className={toneClass(row.rankIc)}>{row.rankIc != null ? sgn(row.rankIc, 4) : "—"}</td>
                            <td className={toneClass(row.longShortNet)}>{row.longShortNet != null ? pc(row.longShortNet, 2) : "—"}</td>
                            <td>{nwT != null ? nf(nwT, 2) : "—"}</td>
                            <td>{days != null ? String(days) : "—"}</td>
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
            <section className="sg-card">
              <TxRegionHead title={t("IC day counts")} sub={t("Chart and table both require at least {n} instruments per period", { n: icTab.minNames ?? 3 })} />
              <div className="fx-rtable sg-card-pad">
                <table className="fx-g">
                  <tbody>
                    <tr><td className="l fx-t3">{t("Predicted periods")}</td><td>{icTab.predictedDays}</td></tr>
                    <tr><td className="l fx-t3">{t("Labelled periods")}</td><td>{icTab.labelledDays}</td></tr>
                    {icTab.pairedPeriods != null && <tr><td className="l fx-t3">{t("Paired periods")}</td><td>{icTab.pairedPeriods}</td></tr>}
                    <tr><td className="l fx-t3">{t("Valid IC periods")}</td><td>{icTab.validIcDays}</td></tr>
                    <tr><td className="l fx-t3">{t("Constant-prediction days")}</td><td>{icTab.constantPredictionDays}</td></tr>
                  </tbody>
                </table>
                {icTab.constantDayNotice && <p className="fx-t3 sg-inline-note">{icTab.constantDayNotice}</p>}
              </div>
            </section>
            <section className="sg-card">
              <TxRegionHead title={icChartKind === "daily" ? t("Rank IC by period") : t("Cumulative Rank IC")}>
                <TxSegmented
                  size="sm"
                  label={t("IC series")}
                  value={icChartKind}
                  onChange={v => setIcChartKind(v as "cumulative" | "daily")}
                  options={[{ value: "cumulative", label: t("Cumulative") }, { value: "daily", label: t("By period") }]}
                />
              </TxRegionHead>
              <div className="sg-card-pad">
                {icFig ? (
                  <div className="fx-rch" data-size="m"><Plot figure={icFig} ariaLabel={t("Rank IC series")} /></div>
                ) : (
                  <p className="fx-why" role="status">{t("No daily IC data.")}</p>
                )}
              </div>
            </section>
            <section className="sg-card">
              <TxRegionHead title={t("IC decay across holding periods")} />
              <div className="sg-card-pad">
                {icDecayFig ? (
                  <div className="fx-rch" data-size="s"><Plot figure={icDecayFig} ariaLabel={t("IC decay")} /></div>
                ) : (
                  <p className="fx-why" role="status">{t("Not enough bars for IC decay.")}</p>
                )}
              </div>
            </section>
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
                { label: t("Assumed cost"), value: `${nf(toTab.costBps, 1)} bps`, unit: toTab.borrowPct ? t("+ {borrow}% borrow", { borrow: nf(toTab.borrowPct, 1) }) : undefined },
              ]}
            />
            <section className="sg-card">
              <TxRegionHead title={t("Gross traded value / portfolio equity")} />
              <div className="sg-card-pad">
                {turnoverFig ? (
                  <div className="fx-rch" data-size="m"><Plot figure={turnoverFig} ariaLabel={t("Turnover by period")} /></div>
                ) : (
                  <p className="fx-why" role="status">{t("No turnover series available.")}</p>
                )}
              </div>
            </section>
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
              <section className="sg-card">
                <TxRegionHead title={t("Settings snapshot")} />
                <div className="fx-rtable sg-card-pad">
                  <table className="fx-g">
                    <tbody>
                      {flattenSettings(ovTab.settings).map(([k, v]) => (
                        <tr key={k}>
                          <td className="l fx-t3">{k}</td>
                          <td className="l fx-num">{v}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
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
