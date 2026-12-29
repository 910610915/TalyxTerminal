/* Signal Research Work view:
   - Unified neutral KPI strip (Rank IC, ICIR, Long-short net, Turnover)
   - Split predictedDays / labelledDays / validIcDays + constant-prediction-day neutral notice + lookahead plain text
   - Solid-surface Plot.tsx quantile cumulative returns & IC decay / cumulative IC charts
   - Live Correlation Matrix in Multi-factor mode (from preflight or completed run). */
import { t } from "../i18n";
import { useMemo, useState } from "react";
import { TxKeyNumbers, TxSegmented, txDelta, type TxKeyNumber } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { Plot } from "../chart/Plot";
import { nf, pc, pct, pp, sgn } from "../shared/format";
import { StatutoryLagNoticeLine } from "../shared/FundamentalsControls";
import {
  buildIcDecayFigure,
  buildIcFigure,
  buildQuantileFigure,
  portfolioBasis,
  isLookaheadLeak,
  lookaheadPlainText,
  type CorrelationMatrix,
  type SignalMetrics,
  type SignalMode,
  type SignalResultsBundle,
  type SignalRunSummary,
} from "./api";

export function signalKeyNumbers(
  metrics: SignalMetrics | null | undefined,
  compared: SignalMetrics | null | undefined,
  compareNumber?: number,
  onTab?: (tab: string) => void,
): TxKeyNumber[] {
  const d = (text: string) => (compared && compareNumber != null ? txDelta(text, `#${compareNumber}`) : undefined);
  const isLongOnly = metrics?.effectivePortfolioMode === "long_only";
  const returnItem: TxKeyNumber = isLongOnly
    ? {
        label: t("Top group net"),
        value: metrics?.topGroupNet != null ? pc(metrics.topGroupNet, 2) : "—",
        unit: metrics?.excessReturn != null ? t("excess {val}", { val: pc(metrics.excessReturn, 2) }) : t("a year"),
        tone: metrics?.topGroupNet == null ? undefined : metrics.topGroupNet > 0 ? "up" : metrics.topGroupNet < 0 ? "down" : undefined,
        delta: metrics?.topGroupNet != null && compared?.topGroupNet != null ? d(pp(metrics.topGroupNet - compared.topGroupNet, 2)) : undefined,
        onClick: onTab ? () => onTab("returns") : undefined,
      }
    : {
        label: t("Long-short net"),
        value: metrics?.longShortNet != null ? pc(metrics.longShortNet, 2) : "—",
        unit: t("a year"),
        tone: metrics?.longShortNet == null ? undefined : metrics.longShortNet > 0 ? "up" : metrics.longShortNet < 0 ? "down" : undefined,
        delta: metrics?.longShortNet != null && compared?.longShortNet != null ? d(pp(metrics.longShortNet - compared.longShortNet, 2)) : undefined,
        onClick: onTab ? () => onTab("returns") : undefined,
      };
  const items: TxKeyNumber[] = [
    {
      label: t("Rank IC"),
      value: metrics?.rankIc != null ? sgn(metrics.rankIc, 4) : "—",
      tone: metrics?.rankIc == null ? undefined : metrics.rankIc > 0 ? "up" : metrics.rankIc < 0 ? "down" : undefined,
      delta: metrics?.rankIc != null && compared?.rankIc != null ? d(sgn(metrics.rankIc - compared.rankIc, 4)) : undefined,
      onClick: onTab ? () => onTab("ic") : undefined,
    },
    {
      label: "ICIR",
      value: metrics?.icir != null ? nf(metrics.icir, 2) : "—",
      delta: metrics?.icir != null && compared?.icir != null ? d(sgn(metrics.icir - compared.icir, 2)) : undefined,
      onClick: onTab ? () => onTab("ic") : undefined,
    },
    returnItem,
    {
      label: t("Turnover"),
      value: metrics?.turnover != null ? pct(metrics.turnover, 0) : "—",
      unit: t("a year"),
      delta: metrics?.turnover != null && compared?.turnover != null ? d(pp(metrics.turnover - compared.turnover, 0)) : undefined,
      onClick: onTab ? () => onTab("turnover") : undefined,
    },
  ];
  return items;
}

export function CorrelationTable({ matrix, title }: { matrix: CorrelationMatrix; title?: string }) {
  if (!matrix.names.length) return null;
  return (
    <section className="sg-card">
      <TxRegionHead title={title ?? t("Factor correlation matrix")} sub={t("Time-averaged cross-sectional Spearman")} />
      <div className="fx-rtable sg-card-pad">
        <table className="fx-g sg-corr-table" aria-label={title ?? t("Factor correlation matrix")}>
          <thead>
            <tr>
              <th className="l">{t("Factor")}</th>
              {matrix.names.map(name => <th key={name}>{name}</th>)}
            </tr>
          </thead>
          <tbody>
            {matrix.names.map((rowName, i) => (
              <tr key={rowName}>
                <td className="l">{rowName}</td>
                {matrix.names.map((colName, j) => {
                  const val = matrix.matrix[i]?.[j];
                  const high = i !== j && val != null && Math.abs(val) >= 0.85;
                  return (
                    <td key={colName} className={high ? "fx-attn" : undefined}>
                      {val == null ? "—" : nf(val, 2)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function SignalWork({
  mode,
  run,
  bundle,
  compareBundle,
  compareNumber,
  liveCorrelation,
  onOpenTab,
}: {
  mode: SignalMode;
  run: SignalRunSummary | null;
  bundle: SignalResultsBundle | null;
  compareBundle: SignalResultsBundle | null;
  compareNumber?: number;
  liveCorrelation: CorrelationMatrix | null;
  onOpenTab(tab: string): void;
}) {
  const [icMode, setIcMode] = useState<"decay" | "cumulative" | "daily">("decay");

  const metrics = bundle?.metrics ?? run?.metrics ?? null;
  const compareMetrics = bundle?.sections.returns?.longShortExposure === compareBundle?.sections.returns?.longShortExposure ? compareBundle?.metrics : null;
  const icTab = bundle?.sections.ic;
  const returnsTab = bundle?.sections.returns;
  const corrMatrix = bundle?.sections.styles?.correlationMatrix ?? liveCorrelation;

  const quantileFig = useMemo(
    () => buildQuantileFigure(returnsTab, compareBundle?.sections.returns, compareNumber),
    [returnsTab, compareBundle?.sections.returns, compareNumber],
  );
  const icFig = useMemo(() => {
    if (icMode === "decay") return buildIcDecayFigure(icTab);
    return buildIcFigure(icTab, icMode);
  }, [icTab, icMode]);

  const predictedDays = icTab?.predictedDays ?? metrics?.predictedDays;
  const labelledDays = icTab?.labelledDays ?? metrics?.labelledDays;
  const validIcDays = icTab?.validIcDays ?? metrics?.validIcDays;
  const constantNotice = icTab?.constantDayNotice ?? (
    metrics?.constantPredictionDays && metrics.constantPredictionDays > 0
      ? t("{count} day(s) had constant predictions across active names; Rank IC is undefined on those days.", { count: metrics.constantPredictionDays })
      : null
  );
  const lookaheadBadge = run?.lookaheadBadge ?? bundle?.lookaheadBadge;
  const lookaheadText = lookaheadPlainText(lookaheadBadge);
  const warnings = bundle?.warnings ?? run?.warnings ?? [];

  return (
    <div className="sg-work-scroll">
      {metrics && (
        <div className="sg-kpi-strip">
          <TxKeyNumbers
            items={signalKeyNumbers(metrics, compareMetrics, compareNumber, onOpenTab)}
            columns={4}
          />
          <StatutoryLagNoticeLine notice={returnsTab?.fundamentalsNotice} />
          <div className="sg-day-counts">
            {predictedDays != null && (
              <span>{t("Predicted periods")}: <b className="fx-num">{predictedDays}</b></span>
            )}
            {labelledDays != null && (
              <span>{t("Labelled periods")}: <b className="fx-num">{labelledDays}</b></span>
            )}
            {icTab?.pairedPeriods != null && <span>{t("Paired periods")} <b className="fx-num">{icTab.pairedPeriods}</b></span>}
            {validIcDays != null && (
              <span>{t("Valid IC periods")}: <b className="fx-num">{validIcDays}</b></span>
            )}
            <span className="fx-t3">{t("IC requires at least {n} instruments", { n: icTab?.minNames ?? metrics.minNames ?? 3 })}</span>
            {metrics.returnClock && (
              <span className="fx-t3">
                {metrics.returnClock === "next_open_to_next_open" ? t("Next open → Next open") : t("Close → Close")}
              </span>
            )}
            {lookaheadText && (
              <span className={isLookaheadLeak(lookaheadBadge) ? "fx-attn" : "fx-t3"}>
                {lookaheadText}
              </span>
            )}
          </div>

          {(constantNotice || returnsTab?.fundingMarkFallbackNotice || returnsTab?.premiumDerivedNotice || warnings.length > 0) && (
            <div className="sg-notices" role="status">
              {constantNotice && <span>{constantNotice}</span>}
              {returnsTab?.fundingMarkFallbackNotice && !warnings.some(w => w.kind === "funding_mark_fallback") && (
                <span>{returnsTab.fundingMarkFallbackNotice}</span>
              )}
              {returnsTab?.premiumDerivedNotice && !warnings.some(w => w.kind === "premium_derived") && (
                <span>{returnsTab.premiumDerivedNotice}</span>
              )}
              {warnings
                .filter(w => w.kind !== "constant_predictions")
                .map((w, idx) => (
                  <span key={idx} className={w.kind === "stale_symbols_removed" ? "fx-watch" : undefined}>
                    {w.message}
                  </span>
                ))}
            </div>
          )}
        </div>
      )}

      {mode === "multi_factor" && corrMatrix && (
        <CorrelationTable matrix={corrMatrix} />
      )}

      {(() => {
        const returnsCard = returnsTab ? (
          <section className="sg-card">
            <TxRegionHead
              title={t("Quantile cumulative returns")}
              sub={portfolioBasis(returnsTab)}
            />
            <div className="sg-card-pad">
              {quantileFig ? (
                <div className="fx-rch" data-size="l">
                  <Plot figure={quantileFig} ariaLabel={t("Quantile cumulative returns")} />
                </div>
              ) : (
                <p className="fx-why" role="status">{t("Not enough cross-sectional bars to plot quantile returns.")}</p>
              )}
            </div>
          </section>
        ) : null;

        const icCard = icTab ? (
          <section className="sg-card">
            <TxRegionHead
              title={icMode === "decay" ? t("IC decay") : icMode === "daily" ? t("Rank IC by period") : t("Cumulative Rank IC")}
              sub={t("Spearman rank correlation (at least {n} instruments)", { n: icTab.minNames ?? 3 })}
            >
              <TxSegmented
                size="sm"
                label={t("IC chart")}
                value={icMode}
                onChange={v => setIcMode(v as "decay" | "cumulative" | "daily")}
                options={[
                  { value: "decay", label: t("Decay") },
                  { value: "cumulative", label: t("Cumulative") },
                  { value: "daily", label: t("By period") },
                ]}
              />
            </TxRegionHead>
            <div className="sg-card-pad">
              {icFig ? (
                <div className="fx-rch" data-size="m">
                  <Plot figure={icFig} ariaLabel={t("Rank IC chart")} />
                </div>
              ) : (
                <p className="fx-why" role="status">{t("No valid IC days in this run.")}</p>
              )}
            </div>
          </section>
        ) : null;

        return !quantileFig && icFig ? <>{icCard}{returnsCard}</> : <>{returnsCard}{icCard}</>;
      })()}
    </div>
  );
}
