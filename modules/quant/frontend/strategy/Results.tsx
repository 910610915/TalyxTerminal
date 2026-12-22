import { ReviewRunButton } from "../shared/ReviewRunButton";
/* Strategy Results: all 14 real sections (Benchmark regression exposure, monthly/yearly, rolling,
   drawdowns, long/short, symbol/industry attribution, cost breakdown, capacity, trade distribution,
   crisis periods, orders, account/margin, custom ctx.stat, settings snapshot) + on-demand neutral tools
   (by_year, strategy_cost_sensitivity, sync millisecond monte_carlo & top-5 profit share).
   ZERO Checks, ZERO Holdout, ZERO 5 empty financial stubs, ZERO native <button>, ZERO color-mix transparent. */
import { intlLocale } from "@talyx/sdk";
import { t } from "../i18n";
import { Report, useReportVisit } from "../shared/Report";
import { memo, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { TxButton, TxIcon, TxSegmented } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { dayText, mdy, nf, pc, pct, sgn, toneClass, when } from "../shared/format";
import { normalizeIntradayMetrics, type ByYearResult, type CostSensitivityResult, type Figure, type MonteCarloResult, type ReportProjection, type ResultsViewData, type Stats, type StrategyApi, type StrategyRun, type StrategyWork } from "./api";
import { exitLabel, utcStamp } from "./TradesTable";
import { benchNames, lookaheadText } from "./Work";
import { settingName } from "./names";
import type { Parameter } from "../objects";
import { Plot } from "../chart/Plot";

export const SECTION_IDS = [
  "summary", "equity", "periods", "rolling", "longShort", "trades",
  "orders", "account", "sectors", "instruments", "style", "costs", "crisis", "settings",
];

export function Why({text}: {text: string}) { return <p className="fx-why" role="status">{text}</p>; }

export function Fig({fig, why, label, size}: {fig?: Figure | null; why?: string; label: string; size?: "s" | "l" | "m" | "dd"}) {
  if (!fig) return <Why text={why ?? t("This chart was not built")} />;
  if ("unavailable" in fig) return <Why text={t("{label} could not be drawn: {unavailable}", { label, unavailable: fig.unavailable })} />;
  return <div className="fx-rch" data-size={size}><Plot figure={fig} ariaLabel={label} /></div>;
}

function Block({title, sub, children}: {title: string; sub?: string; children: ReactNode}) {
  return <div className="qx-block"><TxRegionHead title={title} sub={sub} />{children}</div>;
}
function Grid({head, rows, left = [0]}: {head: ReactNode[]; rows: ReactNode[][]; left?: number[]}) {
  return <div className="fx-rtable"><table className="fx-g">
    {head.length > 0 && <thead><tr>{head.map((item, index) => <th key={index} className={left.includes(index) ? "l" : undefined}>{item}</th>)}</tr></thead>}
    <tbody>{rows.map((row, index) => <tr key={index}>{row.map((cell, at) => <td key={at} className={left.includes(at) ? "l" : undefined}>{cell}</td>)}</tr>)}</tbody>
  </table></div>;
}
function Sec({title, sub, children}: {title: string; sub?: string; children: ReactNode}) {
  return <section className="qx-sec"><TxRegionHead title={title} sub={sub} />{children}</section>;
}
const num = (value: number | null | undefined, digits = 2) => value == null ? "—" : nf(value, digits);
const sgnCell = (value: number | null | undefined, digits = 0, unit = "") =>
  value == null ? "—" : <span className={toneClass(value)}>{sgn(value, digits)}{unit}</span>;

export const dataToText = (value: unknown): string =>
  typeof value === "number" ? mdy(value) : typeof value === "string" && /^\d{4}-\d{2}-\d{2}/.test(value) ? dayText(value.slice(0, 10)) : "";

export interface ComparedRun {
  runId: string; number: number; label: string; stats: Stats | null;
  rows?: Record<string, number | null>; against?: Record<string, number | null>;
  tradeStats?: Record<string, any>; whatDiffers?: string[];
}

const PERCENT = new Set(["Total return", "CAGR", "Volatility", "Max drawdown", "Daily VaR 95%", "Daily CVaR 95%", "Best day", "Worst day"]);
const UNSIGNED = new Set(["Volatility"]);
const statisticLabels: Record<string, string> = {
  "Total return": t("Total return"),
  "Volatility": t("Volatility"),
  "Max drawdown": t("Max drawdown"),
  "Daily VaR 95%": t("Daily VaR 95%"),
  "Daily CVaR 95%": t("Daily CVaR 95%"),
  "Best day": t("Best day"),
  "Worst day": t("Worst day"),
  "Positive days": t("Positive days"),
  "Probabilistic Sharpe": t("Probabilistic Sharpe"),
  "Sharpe": t("Sharpe"),
  "Sortino": t("Sortino"),
  "Calmar": t("Calmar"),
  "Skew": t("Skew"),
  "Excess kurtosis": t("Excess kurtosis"),
};
const rowName = (name: string) => name === "CVaR (95%)" ? "Daily CVaR 95%" : name;
const showRow = (name: string, value: number | null | undefined): ReactNode => {
  if (value == null) return "—";
  const label = rowName(name);
  if (label === "Probabilistic Sharpe") return pct(value, 0);
  if (label === "Positive days") return pct(value, 1);
  if (label === "Days") return nf(value, 0);
  if (UNSIGNED.has(label)) return pct(value, 1);
  if (PERCENT.has(label)) return pc(value, 1);
  return ["Skew", "Excess kurtosis"].includes(label) ? sgn(value, 2) : nf(value, 2);
};
const toned = (name: string, value: number | null | undefined): ReactNode =>
  value == null ? "—" : ["Total return", "CAGR", "Best day", "Worst day"].includes(rowName(name))
    ? <span className={toneClass(value)}>{showRow(name, value)}</span>
    : showRow(name, value);

export function formatOrderPrice(price: number): string {
  const abs = Math.abs(price);
  if (abs === 0) return nf(0, 2);
  if (abs >= 1000) return nf(price, 2);
  if (abs >= 10) return Math.abs(price - Math.round(price * 100) / 100) > 1e-6 ? nf(price, 4) : nf(price, 2);
  if (abs >= 0.1) return nf(price, 5);
  return nf(price, 6);
}

export function Summary({data, run, work, compared = []}: {data: any; run?: StrategyRun; work?: StrategyWork | null; compared?: ComparedRun[]}) {
  const rows = (data.returnStatistics ?? []) as {name: string; run: number | null; benchmark: number | null}[];
  const tiles = data.tiles ?? {};
  const against = data.againstBenchmark ?? {};
  const names = benchNames(data.benchmarkLabel), bench = names.short;
  const first = compared[0];
  const period = run?.settings.data.since ? `${dataToText(run.settings.data.since)} – ${dataToText(run.dataTo ?? run.settings.data.until)}, ` : "";
  const rawRate = data.riskFree?.label;
  const rate = !rawRate || rawRate === "zero" ? t("zero") : rawRate === "13-week T-bill" ? t("13-week T-bill") : rawRate;
  const label = run ? `#${run.number}` : t("This run");
  const extra = [
    [t("Win rate"), run?.stats?.winRate ?? tiles.winRate, (value: number) => pct(value, 1)],
    [t("Profit factor"), run?.stats?.profitFactor ?? tiles.profitFactor, (value: number) => nf(value, 2)],
  ] as const;
  const intraday = normalizeIntradayMetrics(work?.intradayMetrics) ?? normalizeIntradayMetrics(data.intradayMetrics);
  const intradayRows: ReactNode[][] = [];
  if (intraday) {
    if (intraday.peakDrawdown != null) intradayRows.push([t("Intraday peak drawdown"), pc(intraday.peakDrawdown, 2)]);
    if (intraday.peakGrossExposure != null) intradayRows.push([t("Peak gross exposure"), pct(intraday.peakGrossExposure, 1)]);
    if (intraday.peakNetExposure != null) intradayRows.push([t("Peak net exposure"), pc(intraday.peakNetExposure, 1)]);
    if (intraday.peakMarginUsed != null) intradayRows.push([t("Peak margin used"), nf(intraday.peakMarginUsed, 2)]);
    if (intraday.peakMaintenanceMargin != null) intradayRows.push([t("Peak maintenance margin"), nf(intraday.peakMaintenanceMargin, 2)]);
  }
  const shortSample = Boolean(work?.shortSample ?? data.shortSample);
  const shortNotice = work?.shortSampleNotice ?? data.shortSampleNotice ?? t("Short sample (< 60 days): annualized metrics are less stable.");

  return <>
    <Sec
      title={t("Summary")}
      sub={data.annualization === 365
        ? t("{period}annualized over {days} days, risk-free {rate}, benchmark {benchmark}", {period, days: data.annualization, rate, benchmark: names.long})
        : t("{period}annualized over {days} trading days, risk-free {rate}, benchmark {benchmark}", {period, days: data.annualization ?? 252, rate, benchmark: names.long})}
    >
      {shortSample && <div className="qx-differs"><span>{shortNotice}</span></div>}
      {first && (
        <div className="qx-differs">
          <b>{t("What differs")}</b>
          <span>{compared.map(item => `${item.label}: ${(item.whatDiffers ?? []).join(", ") || t("same period")}`).join("; ")}</span>
        </div>
      )}
    </Sec>
    <div className="qx-grid2">
      <Sec title={t("Return statistics")}>
        <Grid
          head={["", label, bench, ...compared.map(item => item.label)]}
          rows={[
            ...rows.filter(item => item.name !== "Days").map(item => [
              statisticLabels[rowName(item.name)] ?? item.name,
              toned(item.name, item.run),
              item.benchmark == null ? "" : toned(item.name, item.benchmark),
              ...compared.map(other => toned(item.name, other.rows?.[item.name])),
            ]),
            ...extra.map(([name, value, show]) => [
              name,
              value == null ? "—" : show(value as number),
              "",
              ...compared.map(other =>
                other.stats && name === t("Win rate") && other.stats.winRate != null ? show(other.stats.winRate)
                  : other.stats && name === t("Profit factor") && other.stats.profitFactor != null ? show(other.stats.profitFactor) : ""),
            ]),
          ]}
        />
      </Sec>
      <Sec title={t("Against {long}", { long: names.long })}>
        <Grid
          head={["", label, ...compared.map(item => item.label)]}
          rows={[
            [t("Alpha, a year"), against.alpha == null ? "—" : <span key="a" className={toneClass(against.alpha)}>{pc(against.alpha, 1)}</span>, ...compared.map(other => other.against?.alpha == null ? "—" : pc(other.against.alpha, 1))],
            [t("Beta to {benchmark}", { benchmark: bench.replace(/ hold$/, "") }), num(against.beta, 2), ...compared.map(other => num(other.against?.beta, 2))],
            [t("Correlation"), num(against.correlation, 2), ...compared.map(other => num(other.against?.correlation, 2))],
            [t("Tracking error"), against.trackingError == null ? "—" : pct(against.trackingError, 1), ...compared.map(other => other.against?.trackingError == null ? "—" : pct(other.against?.trackingError, 1))],
            [t("Information ratio"), num(against.informationRatio, 2), ...compared.map(other => num(other.against?.informationRatio, 2))],
          ]}
        />
      </Sec>
    </div>
    {intradayRows.length > 0 && (
      <Block title={t("Intraday risk")} sub={intraday?.barCount ? t("{count} bars", { count: intraday.barCount }) : undefined}>
        <Grid head={[t("Measure"), label]} rows={intradayRows} />
      </Block>
    )}
    {Object.keys(data.userStats ?? {}).length > 0 && (
      <Block title={t("Strategy statistics")}>
        <Grid head={["", t("Value")]} rows={Object.entries(data.userStats).map(([name, value]) => [name, num(Number(value), 4)])} />
      </Block>
    )}
  </>;
}

const day = (value: unknown): string | undefined =>
  typeof value === "string" && /^\d{4}-\d{2}-\d{2}/.test(value) ? dayText(value.slice(0, 10)) : typeof value === "string" ? value : undefined;

export function EquitySection({
  data,
  missing,
  title = t("Equity and drawdowns"),
  onDrawdown,
  multi,
}: {
  data: any;
  missing: Record<string, string>;
  title?: string;
  multi?: boolean;
  onDrawdown?(span: Stretch): void;
}) {
  return <>
    <TxRegionHead title={title} sub={data.benchmarkLabel ? t("against {benchmarkLabel}", { benchmarkLabel: benchNames(data.benchmarkLabel).short }) : undefined} />
    <Fig fig={data.figures?.equity} why={missing.equity} label={t("Equity")} size="m" />
    <Fig fig={data.figures?.drawdown} why={missing.drawdown} label={t("Underwater")} size="dd" />
    {data.drawdowns?.length > 0 && (
      <Block title={t("Worst drawdowns")}>
        <Grid
          head={["#", t("Depth"), t("Peak"), t("Trough"), t("Recovered"), t("Days"), ""]}
          left={[0, 2, 3, 4, 6]}
          rows={data.drawdowns.map((row: any, at: number) => [
            at + 1,
            pc(row.depth ?? row.drawdown, 1),
            day(row.peak) ?? mdy(row.from ?? row.start),
            day(row.trough) ?? mdy(row.to ?? row.end),
            day(row.recovered) ?? <span key="r" className="fx-t3">{t("not yet")}</span>,
            row.days ?? "",
            onDrawdown ? (
              <TxButton
                key="go"
                variant="quiet"
                size="sm"
                className="qx-dd-go"
                title={multi ? t("Show the rebalances in this drawdown") : t("Show the trades in this drawdown")}
                onClick={() => onDrawdown({
                  n: at + 1,
                  from: Date.parse(String(row.peak).slice(0, 10) + "T00:00:00Z"),
                  to: Date.parse(String(row.recovered ?? row.trough).slice(0, 10) + "T23:59:59Z"),
                })}
              >
                {multi ? t("Rebalances") : t("Trades")} <TxIcon name="chevron" />
              </TxButton>
            ) : "",
          ])}
        />
      </Block>
    )}
  </>;
}

/** Monthly return heat intensity bucket (1-5) + direction for CSS color-mix with --tx-up/--tx-down. */
function heatAttrs(value: number, top: number): {"data-heat"?: string; "data-tone"?: string} {
  if (Math.abs(value) < 5e-5) return {};
  const level = Math.max(1, Math.min(5, Math.ceil((Math.abs(value) / (top || 1)) * 5)));
  return {"data-heat": String(level), "data-tone": value >= 0 ? "up" : "down"};
}

export interface Stretch {n?: number; label?: string; from: number; to: number}

export function Periods({
  data,
  byYear,
  byYearBusy,
  onRunByYear,
  onPeriod,
  multi,
}: {
  data: any;
  byYear?: ByYearResult | null;
  byYearBusy?: boolean;
  onRunByYear?(): void;
  onPeriod?(stretch: Stretch): void;
  multi?: boolean;
}) {
  const months = Array.from({length: 12}, (_, month) =>
    new Date(Date.UTC(2000, month, 1)).toLocaleDateString(intlLocale(), {month: "short", timeZone: "UTC"}),
  );
  const what = multi ? "rebalances" : "trades";
  const go = (label: string, from: number, to: number) => onPeriod?.({label, from, to: to - 1});
  const cell = (text: string, title: string, label: string, from: number, to: number) =>
    onPeriod ? (
      <TxButton variant="quiet" size="sm" className="qx-cellgo" title={t("{title}: show the {what}", { title, what })} onClick={() => go(label, from, to)}>
        {text}
      </TxButton>
    ) : text;
  const table = (data.table ?? []) as {year: number; months: (number | null)[]; total: number | null; benchmark: number | null}[];
  const top = Math.max(0, ...table.flatMap(row => row.months.map(value => Math.abs(value ?? 0))));

  return <>
    <div className="qx-grid2 qx-periods">
      <Sec title={t("Annual returns")}><Fig fig={data.figures?.yearly} label={t("Annual returns")} size="s" /></Sec>
      <Sec title={t("Monthly returns")} sub="%">
        {table.length === 0 ? (
          <Why text={t("Not enough data in this range to show monthly returns")} />
        ) : (
          <div className="fx-rtable">
            <table className="fx-g qx-heat" aria-label={t("Monthly returns")}>
              <thead>
                <tr>
                  <th />
                  {months.map(name => <th key={name}>{name}</th>)}
                  <th>{t("Year")}</th>
                  <th>{benchNames(data.benchmarkLabel).short}</th>
                </tr>
              </thead>
              <tbody>
                {table.map(row => (
                  <tr key={row.year}>
                    <th className="l">{cell(String(row.year), String(row.year), String(row.year), Date.UTC(row.year, 0, 1), Date.UTC(row.year + 1, 0, 1))}</th>
                    {row.months.map((value, at) =>
                      value == null ? <td key={at} /> : (
                        <td key={at} {...heatAttrs(value, top)} title={pc(value, 2)}>
                          {cell(sgn(value * 100, 1), `${months[at]} ${row.year} ${pc(value, 2)}`, `${months[at]} ${row.year}`, Date.UTC(row.year, at, 1), Date.UTC(row.year, at + 1, 1))}
                        </td>
                      ),
                    )}
                    <td>{sgnCell(row.total == null ? null : row.total * 100, 1, "%")}</td>
                    <td className="fx-t3">{row.benchmark == null ? "" : sgn(row.benchmark * 100, 1) + "%"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Sec>
    </div>

    <div className="qx-note2">
      <span>{t("Independent annual reruns (resetting capital each calendar year)")}</span>
      {onRunByYear && (
        <TxButton size="sm" variant="quiet" disabled={byYearBusy} onClick={onRunByYear}>
          {byYearBusy ? t("Running each year…") : byYear?.years?.length ? t("Re-run each year") : t("Run each year separately")}
        </TxButton>
      )}
    </div>
    {byYear?.years && byYear.years.length > 0 && (
      <Block title={t("Each year separately")}>
        <Grid
          head={[t("Year"), t.c("performance", "Return"), t("Sharpe"), t("Max drawdown"), t("Trades")]}
          left={[0]}
          rows={byYear.years.map(y => [
            String(y.year),
            y.stats?.totalReturn == null ? "—" : <span key="r" className={toneClass(y.stats.totalReturn)}>{pc(y.stats.totalReturn, 1)}</span>,
            num(y.stats?.sharpe, 2),
            y.stats?.maxDrawdown == null ? "—" : pc(y.stats.maxDrawdown, 1),
            String(y.stats?.trades ?? 0),
          ])}
        />
      </Block>
    )}
  </>;
}

export function Rolling({data, bench}: {data: any; bench?: string | null}) {
  if (data.longerThanRun) return <Why text={t("Window longer than the run")} />;
  const panes: [string, Figure | null | undefined, string][] = [
    [t("Sharpe"), data.figures?.sharpe, t("Rolling Sharpe")],
    [t("Beta to {benchmark}", { benchmark: benchNames(bench).short.replace(/ hold$/, "") }), data.figures?.beta, t("Rolling beta")],
    [t("Volatility"), data.figures?.volatility, t("Rolling volatility")],
  ];
  return <div className="qx-grid3">{panes.map(([title, fig, label]) => <div key={label} className="qx-pane"><h4>{title}</h4><Fig fig={fig} label={label} size="s" /></div>)}</div>;
}

export function LongShort({data, multi}: {data: any; multi?: boolean}) {
  const exposure = <div className="qx-pane"><h4>{t("Gross and net exposure")}</h4><Fig fig={data.figures?.exposure} label={t("Exposure")} size="s" /></div>;
  const turnover = <div className="qx-pane"><h4>{t("Turnover")}</h4><Fig fig={data.figures?.turnover} label={t("Turnover")} size="s" /></div>;
  if (!multi) return <div className="qx-grid2">{exposure}{turnover}</div>;
  return <>
    <div className="qx-grid2">
      <div className="qx-pane"><h4>{t("Each leg against the market")}</h4><Fig fig={data.figures?.legs} label={t("Legs")} size="s" /></div>
      {exposure}
    </div>
    <div className="qx-grid1">{turnover}</div>
  </>;
}

export function TradesSection({
  data,
  monteCarlo,
  monteCarloBusy,
  onRunMonteCarlo,
  onTrade,
  multi,
  compared = [],
}: {
  data: any;
  monteCarlo?: MonteCarloResult | null;
  monteCarloBusy?: boolean;
  onRunMonteCarlo?(): void;
  onTrade?(id: number): void;
  multi?: boolean;
  compared?: ComparedRun[];
}) {
  const split = data.split ?? {};
  const money = (value: number | null | undefined): ReactNode =>
    value == null ? "—" : <span className={toneClass(value)}>{sgn(value, 2)}</span>;
  const win = (value: {pnl: number; trade: number} | undefined, own = false): ReactNode =>
    value ? <>
      {money(value.pnl)}{" "}
      {onTrade && own ? (
        <TxButton variant="quiet" size="sm" title={t("Show this trade on Work")} onClick={() => onTrade(value.trade)}>#{value.trade}</TxButton>
      ) : (
        <span className="fx-t3">#{value.trade}</span>
      )}
    </> : "—";
  const cells = (show: (stats: any) => ReactNode): ReactNode[] => [show(split.all ?? {}), show(split.long ?? {}), show(split.short ?? {}), ...compared.map(other => show(other.tradeStats ?? {}))];
  const stat = (key: string, show: (value: any) => ReactNode) => (stats: any) => stats?.[key] == null ? "—" : show(stats[key]);
  const row = (label: string, show: (stats: any) => ReactNode): ReactNode[] => [label, ...cells(show)];

  return <>
    <Sec title={multi ? t("Positions") : t("Trades")} sub={multi ? t("round trips: entry to exit or side change, net of their own costs") : t("closed round trips")}>
      <Grid
        head={[multi ? t("Round trips") : t("Statistics"), t("All"), t.c("position side", "Long"), t.c("position side", "Short"), ...compared.map(other => t("{label}, all", { label: other.label }))]}
        rows={[
          row(t("Trades"), stat("trades", value => nf(value, 0))),
          row(t("Net P&L"), stat("pnl", value => money(value))),
          row(t("Win rate"), stat("winRate", value => pct(value, 1))),
          row(t("Profit factor"), stat("profitFactor", value => nf(value, 2))),
          row(t("Payoff, average win ÷ loss"), stat("payoff", value => nf(value, 2))),
          row(t("Average win"), stat("averageWin", value => money(value))),
          row(t("Average loss"), stat("averageLoss", value => money(value))),
          row(t("Expectancy a trade"), stat("expectancy", value => money(value))),
          ...(["largestWin", "largestLoss"] as const).map(key => [
            key === "largestWin" ? t("Largest win") : t("Largest loss"),
            ...[split.all, split.long, split.short].map(stats => win(stats?.[key], true)),
            ...compared.map(other => win(other.tradeStats?.[key])),
          ]),
          row(t("Most losses in a row"), stat("mostLossesInARow", value => String(value))),
          row(t("Bars held"), stat("barsHeld", value => nf(value, 1))),
          row(t("Bars held, winners"), stat("barsHeldWinners", value => nf(value, 1))),
          row(t("Bars held, losers"), stat("barsHeldLosers", value => nf(value, 1))),
          row(t("Average MAE"), stat("averageMae", value => pc(value, 2))),
          row(t("Average MFE"), stat("averageMfe", value => pc(value, 2))),
        ]}
      />
    </Sec>
    <Block title={t("By exit")}>
      <Grid
        head={[t.c("trade", "Exit"), t("Trades"), t("Net P&L"), t("Win rate"), t("Bars held")]}
        left={[0]}
        rows={(data.byExit ?? []).map((item: any) => [exitLabel(item.exit), item.trades, sgnCell(item.pnl, 0), pct(item.winRate, 0), num(item.averageBars, 1)])}
      />
    </Block>
    <div className="qx-grid2">
      <Sec title={multi ? t("Return a position") : t("Return a trade")} sub={t("% of notional")}><Fig fig={data.figures?.returns} label={t("Return of each trade")} size="s" /></Sec>
      <Sec title={multi ? t("Days held") : t("Bars held")}><Fig fig={data.figures?.held} label={t("Bars held")} size="s" /></Sec>
    </div>
    <div className="qx-grid2">
      <Sec title={t("Adverse excursion and result")} sub={t("MAE · return")}><Fig fig={data.figures?.mae} label={t("Worst move against")} size="s" /></Sec>
      <Sec title={t("Favourable excursion and result")}><Fig fig={data.figures?.mfe} label={t("Best move for")} size="s" /></Sec>
    </div>

    <div className="qx-note2">
      <span>{t("Bootstrap trade-order shuffle (Monte Carlo) & profit concentration")}</span>
      {onRunMonteCarlo && (
        <TxButton size="sm" variant="quiet" disabled={monteCarloBusy} onClick={onRunMonteCarlo}>
          {monteCarloBusy ? t("Sampling…") : monteCarlo ? t("Re-sample 500×") : t("Run Monte Carlo (500×)")}
        </TxButton>
      )}
    </div>
    {monteCarlo && (
      <Block title={t("Monte Carlo & concentration")} sub={t("{sims} shuffles · {trades} trades", { sims: monteCarlo.simulations, trades: monteCarlo.trades })}>
        <Grid
          head={[t("Measure"), t("Value")]}
          left={[0]}
          rows={[
            [t("Top 5 trades share of profit"), monteCarlo.topFiveShare == null ? "—" : pct(monteCarlo.topFiveShare, 1)],
            [t("Median shuffled max drawdown"), monteCarlo.drawdown?.p50 != null ? pc(monteCarlo.drawdown.p50, 1) : monteCarlo.drawdown?.median != null ? pc(monteCarlo.drawdown.median, 1) : "—"],
            [t("95th percentile max drawdown"), monteCarlo.drawdown?.p95 != null ? pc(monteCarlo.drawdown.p95, 1) : "—"],
            [t("99th percentile max drawdown"), monteCarlo.drawdown?.p99 != null ? pc(monteCarlo.drawdown.p99, 1) : "—"],
          ]}
        />
      </Block>
    )}
  </>;
}

const ORDER_TYPES: Record<string, string> = {
  "Market": t.c("order type", "Market"),
  "Limit": t.c("order type", "Limit"),
  "Stop market": t.c("order type", "Stop market"),
  "Stop limit": t.c("order type", "Stop limit"),
  "Take profit": t.c("order type", "Take profit"),
  "Take profit limit": t.c("order type", "Take profit limit"),
  "Trailing stop": t.c("order type", "Trailing stop"),
  "Trailing stop limit": t.c("order type", "Trailing stop limit"),
  "Market to limit": t.c("order type", "Market to limit"),
};
const ORDER_STATES: Record<string, string> = {
  "All": t.c("order status", "All"),
  "Filled": t.c("order status", "Filled"),
  "Rejected": t.c("order status", "Rejected"),
  "Canceled": t.c("order status", "Canceled"),
  "Expired": t.c("order status", "Expired"),
  "Partly filled": t.c("order status", "Partly filled"),
  "Open": t.c("order status", "Open"),
  "Triggered": t.c("order status", "Triggered"),
  "Unfilled at end": t.c("order status", "Unfilled at end"),
  "Liquidation stop": t.c("order status", "Liquidation stop"),
};

export function OrdersSection({api, runId, cell, counts, onOrder}: {api: StrategyApi; runId: string; cell?: number | null; counts: Record<string, number>; onOrder?(order: Record<string, any>): void}) {
  const orders = useReportVisit<HTMLDivElement>();
  const [status, setStatus] = useState("All");
  const [inspected, setInspected] = useState<number | string | null>(null);
  const all = Object.values(counts).reduce((sum, value) => sum + value, 0);
  const statuses = ["All", ...Object.keys(counts)];
  const [rows, setRows] = useState<Record<string, any>[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);
  const load = (offset: number, seq: number) =>
    api.orders(runId, {status, offset, limit: 500, cell}).then(page => {
      if (seq !== seqRef.current) return;
      setError(null);
      setRows(current => (offset ? [...current, ...page.rows] : page.rows));
      setTotal(page.total);
      setNext(page.nextOffset);
    }, reason => {
      if (seq !== seqRef.current) return;
      setError(reason instanceof Error ? reason.message : String(reason));
    });
  useEffect(() => {
    if (!orders.visited) return;
    const seq = ++seqRef.current;
    setError(null);
    setRows([]);
    setTotal(null);
    setNext(null);
    void load(0, seq);
    return () => { seqRef.current++; };
  }, [runId, status, cell, orders.visited]);

  const sideLabel = (side: unknown) => side === "Buy" ? t("Buy") : side === "Sell" ? t("Sell") : String(side ?? "");

  return <>
    <div className="qx-tfilters">
      <TxSegmented label={t("Order status")} size="sm" value={status} options={statuses.map(value => ({value, label: `${ORDER_STATES[value] ?? value} ${value === "All" ? all : counts[value]}`}))} onChange={setStatus} />
      <span className="tx-spacer" />
      <span className="fx-t3">{total != null ? t("{total} of {all} orders", { total, all }) : !error && t("Loading…")}</span>
    </div>
    {error && <p className="fx-empty" role="alert">{error}</p>}
    <div ref={orders.ref} className="fx-rtable" aria-busy={total === null && !error}
      style={total === null && !error ? { minHeight: 28 + Math.min(10, status === "All" ? all : counts[status]) * 26 } : undefined}>
      <table className="fx-g" aria-label={t("Orders")}>
        <thead>
          <tr>
            <th className="l">{t("Placed, UTC")}</th>
            <th className="l">{t("Side")}</th>
            <th className="l">{t("Type")}</th>
            <th>{t("Qty")}</th>
            <th>{t("Filled")}</th>
            <th>{t("Price")}</th>
            <th className="l">{t("Status")}</th>
            <th className="l">{t("Reason")}</th>
            <th className="l">{t("Tag")}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row, idx) => (
            <tr key={row.id ?? idx} aria-current={inspected !== null && row.id === inspected ? "true" : undefined}
              onClick={onOrder && (() => { setInspected(row.id ?? null); onOrder(row); })}>
              <td className="l">{utcStamp(row.time)}</td>
              <td className="l">{sideLabel(row.side)}</td>
              <td className="l">{ORDER_TYPES[row.type] ?? row.type}</td>
              <td>{num(row.qty, 4)}</td>
              <td>{row.filled == null ? "—" : num(row.filled, 4)}</td>
              <td>{row.price == null ? "—" : formatOrderPrice(Number(row.price))}</td>
              <td className="l" data-status={row.status}>{ORDER_STATES[row.status] ?? row.status}</td>
              <td className="l">{row.reason ?? ""}</td>
              <td className="l">{row.tag ?? row.linked ?? ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    {next !== null && <TxButton variant="quiet" size="sm" onClick={() => void load(next, seqRef.current)}>{t("Load more")}</TxButton>}
  </>;
}

export function AccountSection({data}: {data: any}) {
  const events = (data.marginEvents ?? []) as {time: number; event: string; detail: string}[];
  return <>
    <Fig fig={data.figures?.balance} label={t("Balance and margin")} />
    {events.length ? (
      <Block title={t("Margin events")}>
        <Grid head={[t("Time, UTC"), t("Event"), t("Detail")]} left={[0, 1, 2]} rows={events.map(row => [utcStamp(row.time), row.event, row.detail])} />
      </Block>
    ) : (
      <p className="fx-t3">{t("No margin events")}</p>
    )}
  </>;
}

export function SectorsSection({data}: {data: any}) {
  const sectors = (data.sectors ?? []) as {sector: string; net: number; gross: number; costs: number; names: number}[];
  const totalCost = (row: any) =>
    typeof row.costs === "number"
      ? row.costs
      : (row.fees ?? 0) + (row.spread ?? 0) + (row.impact ?? 0) + (row.funding ?? 0) + (row.borrow ?? 0);
  const rank = (title: string, rows: any[]) =>
    rows.length > 0 ? (
      <Block title={title}>
        <Grid head={[t("Name"), t("Net"), t("Costs"), t("Trades")]} rows={rows.map(row => [row.instrument ?? row.name, sgnCell(row.pnl, 2), num(totalCost(row), 2), row.trades])} />
      </Block>
    ) : null;
  return <>
    {data.account?.marginInterest > 0 && <p>{t("Account margin interest")} · {nf(data.account.marginInterest, 2)}</p>}
    {sectors.length > 0 && (
      <Block title={t("By sector")}>
        <Grid head={[t("Sector"), t("Net"), t("Gross"), t("Costs"), t("Names")]} rows={sectors.map(row => [row.sector ?? t("Sector unavailable"), sgnCell(row.net, 2), num(row.gross, 2), num(row.costs, 2), row.names])} />
      </Block>
    )}
    {rank(t("Most made"), data.mostMade ?? [])}
    {rank(t("Most lost"), data.mostLost ?? [])}
  </>;
}

const INSTRUMENT_COST_COLUMNS = [
  {key: "fees", label: () => t("Fees")},
  {key: "tax", label: () => t("Tax")},
  {key: "spread", label: () => t.c("trading costs", "Spread")},
  {key: "impact", label: () => t("Impact")},
  {key: "funding", label: () => t("Funding")},
  {key: "swap", label: () => t("Swap")},
  {key: "borrow", label: () => t("Borrow")},
] as const;

export function instrumentCostColumns(
  rows: Record<string, any>[],
  projection?: ReportProjection | null,
): (typeof INSTRUMENT_COST_COLUMNS)[number][] {
  if (projection?.instrumentColumns?.length) {
    const allowed = new Set(projection.instrumentColumns);
    return INSTRUMENT_COST_COLUMNS.filter(col => allowed.has(col.key));
  }
  return INSTRUMENT_COST_COLUMNS.filter(col => {
    if (col.key === "fees" || col.key === "spread" || col.key === "impact") return true;
    if (col.key === "tax") return Boolean(projection?.hasTax) || rows.some(r => Number(r.tax ?? 0) !== 0);
    if (col.key === "funding") return Boolean(projection?.hasFunding) || rows.some(r => Number(r.funding ?? 0) !== 0);
    if (col.key === "swap") return Boolean(projection?.hasSwap) || rows.some(r => Number(r.swap ?? 0) !== 0);
    if (col.key === "borrow") return Boolean(projection?.hasBorrow) || rows.some(r => Number(r.borrow ?? 0) !== 0);
    return false;
  });
}

export function InstrumentsSection({data, projection}: {data: any; projection?: ReportProjection | null}) {
  const rows = (data.rows ?? []) as Record<string, any>[];
  const costCols = instrumentCostColumns(rows, projection);
  const sum = (key: string) => rows.reduce((total, row) => total + Number(row[key] ?? 0), 0);
  const cost = (value: number) => nf(-(value ?? 0), 2);
  const baseCounts = new Map<string, number>();
  for (const row of rows) {
    const base = String(row.instrument ?? "").split(/[/-]/)[0];
    baseCounts.set(base, (baseCounts.get(base) ?? 0) + 1);
  }
  const displayName = (name: string) => {
    const base = name.split(/[/-]/)[0];
    return (baseCounts.get(base) ?? 0) > 1 ? name : base;
  };
  const firstColHeader = projection?.hasContractMultiplier ? t("Contract") : t("Instrument");
  return <>
    <Grid
      head={[firstColHeader, t("Trades"), t("Net P&L"), t("Win rate"), t("A trade"), ...costCols.map(col => col.label())]}
      rows={[
        ...rows.map(row => {
          const perTrade = row.perTrade ?? (row.trades ? row.pnl / row.trades : null);
          return [
            displayName(String(row.instrument ?? "")),
            row.trades,
            sgnCell(row.pnl, 2),
            row.winRate == null ? "—" : pct(row.winRate, 1),
            sgnCell(perTrade, 2),
            ...costCols.map(col => cost(Number(row[col.key] ?? 0))),
          ];
        }),
        ...(rows.length > 1 ? [[t("Total"), sum("trades"), sgnCell(sum("pnl"), 2), "", "", ...costCols.map(col => cost(sum(col.key)))]] : []),
      ]}
    />
    {data.figures?.cumulative && (
      <Block title={projection?.hasContractMultiplier ? t("Cumulative P&L by contract") : t("Cumulative P&L by instrument")}>
        <Fig fig={data.figures.cumulative} label={t("Cumulative P&L")} size="m" />
      </Block>
    )}
  </>;
}

/** Benchmark regression exposure ONLY — zero 5 empty financial stubs. */
export function StyleSection({data}: {data: any}) {
  const exposures = (data.exposures ?? []) as {style: string; exposure: number | null; contribution: number | null}[];
  if (!exposures.length && data.specific == null) {
    return <Why text={t("No benchmark series was available for regression exposure.")} />;
  }
  return <>
    <Grid
      head={[t("Component"), t("Exposure (beta)"), t("Contribution a year")]}
      left={[0]}
      rows={[
        ...exposures.map(row => [row.style, num(row.exposure, 2), row.contribution == null ? "—" : pc(row.contribution, 1)]),
        [t("Residual (alpha)"), "", data.specific == null ? "—" : pc(data.specific, 1)],
      ]}
    />
  </>;
}

const COST_ROW_LABELS: Record<string, string> = {
  "Gross P&L": t("Gross P&L"),
  "Net P&L": t("Net P&L"),
  "Fees": t("Fees"),
  "Tax": t("Tax"),
  "Spread": t.c("trading costs", "Spread"),
  "Impact": t("Impact"),
  "Borrow": t("Borrow"),
  "Funding": t("Funding"),
  "Swap": t("Swap"),
};

export function CostsSection({
  data,
  projection,
  sensitivity,
  sensitivityBusy,
  onRunSensitivity,
}: {
  data: any;
  projection?: ReportProjection | null;
  sensitivity?: CostSensitivityResult | null;
  sensitivityBusy?: boolean;
  onRunSensitivity?(): void;
}) {
  const allRows = (data.breakdown ?? []) as {name: string; amount: number; shareOfGross: number | null; shareOfCapital: number | null; off?: boolean}[];
  const allowedCostRows = projection?.costRows?.length ? new Set(projection.costRows) : null;
  const rows = allowedCostRows
    ? allRows.filter(row => row.name === "Gross P&L" || row.name === "Net P&L" || allowedCostRows.has(row.name) || Math.abs(row.amount ?? 0) > 1e-9)
    : allRows;
  const top = Math.max(...rows.map(row => Math.abs(row.amount ?? 0)), 1e-9);
  const isTotal = (name: string) => name === "Gross P&L" || name === "Net P&L";

  return <>
    <Sec title={t("From gross to net")} sub={data.currency || undefined}>
      <div className="qx-bars" role="table" aria-label={t("From gross to net")}>
        {rows.map(row => (
          <div key={row.name} className="qx-barrow" role="row" data-total={isTotal(row.name) ? "" : undefined}>
            <span>{COST_ROW_LABELS[row.name] ?? row.name}</span>
            <span className="qx-bartrack"><i style={{width: `${Math.max(Math.abs(row.amount ?? 0) / top * 100, row.amount ? 1 : 0)}%`}} data-kind={isTotal(row.name) ? "total" : "cost"} /></span>
            <span className={isTotal(row.name) && row.amount ? (row.amount > 0 ? "up" : "down") : undefined}>{row.off ? t("off") : nf(row.amount, 2)}</span>
            <span className="fx-t3">{isTotal(row.name) ? (row.shareOfCapital == null ? "" : pc(row.shareOfCapital, 1)) : row.shareOfGross == null ? "" : pct(row.shareOfGross, 0)}</span>
          </div>
        ))}
      </div>
      {projection?.fxNoOvernightSwap && (
        <div className="qx-note2"><span>{t("Spot FX simulation includes spread; overnight swap is only modeled on MT5 CFD accounts.")}</span></div>
      )}
    </Sec>

    <div className="qx-note2">
      <span title={t("Multiples scale commissions, tax, spread, slippage and impact. Interest and funding rates stay fixed.")}>{t("Cost multiples & capital capacity sensitivity")}</span>
      {onRunSensitivity && (
        <TxButton size="sm" variant="quiet" disabled={sensitivityBusy} onClick={onRunSensitivity}>
          {sensitivityBusy ? t("Running sensitivity…") : sensitivity ? t("Re-run sensitivity") : t("Run cost & capital sensitivity")}
        </TxButton>
      )}
    </div>

    {sensitivity?.costMultiples && sensitivity.costMultiples.length > 0 && (
      <Block title={t("Cost sensitivity")}>
        <Grid
          head={[t("Cost multiple"), t.c("performance", "Return"), "CAGR", t("Sharpe"), t("Max drawdown")]}
          left={[0]}
          rows={sensitivity.costMultiples.map(item => {
            const st = item.stats ?? item;
            const mult = item.costMultiple ?? item.multiple;
            return [
              item.label ?? (mult != null ? `${mult}×` : "—"),
              st.totalReturn == null ? "—" : <span key="r" className={toneClass(st.totalReturn)}>{pc(st.totalReturn, 1)}</span>,
              st.cagr == null ? "—" : <span key="c" className={toneClass(st.cagr)}>{pc(st.cagr, 1)}</span>,
              num(st.sharpe, 2),
              st.maxDrawdown == null ? "—" : pc(st.maxDrawdown, 1),
            ];
          })}
        />
      </Block>
    )}

    {sensitivity?.capitals && sensitivity.capitals.length > 0 && (
      <Block title={t("Capacity by capital")}>
        <Grid
          head={[t("Capital"), t.c("performance", "Return"), "CAGR", t("Sharpe"), t("Max drawdown")]}
          left={[0]}
          rows={sensitivity.capitals.map(item => {
            const st = item.stats ?? item;
            return [
              item.label ?? nf(item.capital, 0),
              st.totalReturn == null ? "—" : <span key="r" className={toneClass(st.totalReturn)}>{pc(st.totalReturn, 1)}</span>,
              st.cagr == null ? "—" : <span key="c" className={toneClass(st.cagr)}>{pc(st.cagr, 1)}</span>,
              num(st.sharpe, 2),
              st.maxDrawdown == null ? "—" : pc(st.maxDrawdown, 1),
            ];
          })}
        />
      </Block>
    )}
  </>;
}

const crisisNames: Record<string, string> = {
  "2018 Q4 sell-off": t("2018 Q4 sell-off"),
  "COVID crash": t("COVID crash"),
  "2022 rate hikes": t("2022 rate hikes"),
  "2023 regional banks": t("2023 regional banks"),
  "Aug 2024 yen carry unwind": t("Aug 2024 yen carry unwind"),
  "2025 tariff shock": t("2025 tariff shock"),
  "May 2021 crash": t("May 2021 crash"),
  "LUNA collapse": t("LUNA collapse"),
  "FTX collapse": t("FTX collapse"),
  "Aug 2024 unwind": t("Aug 2024 unwind"),
  "Oct 2025 deleveraging": t("Oct 2025 deleveraging"),
};

export function CrisisSection({data, run, bench}: {data: any; run?: StrategyRun; bench?: string | null}) {
  const rows = ((data.periods ?? []) as any[]).filter(row => row.covered);
  if (!rows.length) return <Why text={t("None inside this run's period")} />;
  return <Grid
    head={[t("Period"), t("From"), t("To"), run ? `#${run.number}` : t("This run"), benchNames(bench).short, t("Max drawdown inside")]}
    left={[0, 1, 2]}
    rows={rows.map(row => [
      crisisNames[row.name] ?? row.name,
      day(row.from) ?? "",
      day(row.to) ?? "",
      sgnCell(row.return == null ? null : row.return * 100, 1, "%"),
      row.benchmark == null ? "—" : sgnCell(row.benchmark * 100, 1, "%"),
      row.maxDrawdown == null ? "—" : pc(row.maxDrawdown, 1),
    ])}
  />;
}

const show = (value: unknown) =>
  value === null || value === undefined ? "—"
    : typeof value === "boolean" ? (value ? t("on") : t("off"))
      : typeof value === "number" ? value.toLocaleString("en-US", {maximumFractionDigits: 4})
        : typeof value === "object" ? JSON.stringify(value) : String(value);

function formatStrategySettingValue(key: string, value: unknown): string {
  const bare = key.replace(/^run\./, "");
  if (bare === "fill") {
    return value === "nextOpen" ? t("Next bar open") : value === "nextClose" ? t("Next bar close") : show(value);
  }
  if (bare === "shorting") {
    return value === "allowed" ? t("Allowed") : value === "off" ? t("Off") : show(value);
  }
  if (bare === "halted") {
    return value === "hold" ? t("Hold until trading resumes") : show(value);
  }
  if (bare === "benchmark.kind") {
    return value === "hold" ? t("Buy & hold")
      : value === "equal" ? t("Equal-weight hold")
      : value === "symbol" ? t("Symbol")
      : value === "none" ? t("No benchmark") : show(value);
  }
  if (bare === "exchange.stopTrigger") {
    return value === "last" ? t("Last price") : value === "mark" ? t("Mark price") : value === "index" ? t("Index price") : show(value);
  }
  if (bare === "costs.feeSource") {
    return value === "exchange" ? t("Exchange default") : value === "custom" ? t("Custom") : show(value);
  }
  if (bare === "riskFree.basis") {
    return value === "zero" ? t("Zero") : (value === "irx" || value === "tbill") ? t("13-week T-bill (^IRX)") : value === "fixed" ? t("Fixed") : show(value);
  }
  return show(value);
}

const LAYER_LABELS: Record<string, string> = {
  "Account": t("Account"),
  "Execution": t("Execution"),
  "Data": t("Data"),
  "Parameters": t("Parameters"),
  "Costs": t("Costs"),
  "Exchange": t("Exchange"),
};

export function SettingsSection({data, run, parameters, onUse}: {data: any; run: StrategyRun; parameters?: Parameter[]; onUse?(): void}) {
  const rows: ReactNode[][] = [];
  if (Array.isArray(data.layers)) {
    for (const row of data.layers) {
      rows.push([LAYER_LABELS[row.layer] ?? row.layer, settingName(row.setting, parameters), formatStrategySettingValue(String(row.setting ?? ""), row.then)]);
    }
  } else {
    if (data.capital != null) rows.push([t("Account"), t("Capital"), `${show(data.capital)} ${data.currency ?? ""}`.trim()]);
    if (data.fill) rows.push([t("Execution"), t("Fill at"), formatStrategySettingValue("fill", data.fill)]);
    if (data.shorting != null) rows.push([t("Execution"), t("Shorting"), formatStrategySettingValue("shorting", data.shorting)]);
    if (data.maxPosition != null) rows.push([t("Account"), t("Max position"), pct(data.maxPosition, 1)]);
    if (data.resolvedUntil) rows.push([t("Data"), t("Resolved until"), String(data.resolvedUntil)]);
    if (data.freezeId) rows.push([t("Data"), t("Freeze ID"), String(data.freezeId)]);
    const effective = data.settings?.run;
    if (effective) {
      for (const group of ["costs", "exchange"]) {
        for (const [key, value] of Object.entries(effective[group] ?? {})) {
          if (value != null) {
            const fullKey = `${group}.${key}`;
            rows.push([group === "costs" ? t("Costs") : t("Exchange"), settingName(fullKey), formatStrategySettingValue(fullKey, value)]);
          }
        }
      }
      const commission = data.instruments?.[0]?.commission;
      if (commission?.perShare > 0) {
        rows.push([t("Costs"), t("Commission"), t("${rate}/share · ${min} min", {rate: commission.perShare, min: commission.minimum})]);
      }
      if (commission?.maximumRate) rows.push([t("Costs"), t("Commission cap"), pct(commission.maximumRate, 2)]);
      if (effective.benchmark) {
        rows.push([t("Data"), t("Benchmark"), effective.benchmark.symbol ?? formatStrategySettingValue("benchmark.kind", effective.benchmark.kind)]);
      }
    }
    for (const [k, v] of Object.entries(data.params ?? {})) {
      rows.push([t("Parameters"), settingName(k, parameters), show(v)]);
    }
  }
  return <>
    <Grid head={[t("Layer"), t("Setting"), `#${run.number}`]} left={[0, 1, 2]} rows={rows} />
    {onUse && <div className="qx-note2">
      <TxButton size="sm" onClick={onUse}>{t("Apply #{number}'s settings", { number: run.number })}</TxButton>
    </div>}
  </>;
}

export const SECTION_TITLES: Record<string, [string, string?]> = {
  summary: [t("Summary")],
  equity: [t("Equity and drawdowns")],
  periods: [t("Returns by period")],
  rolling: [t("Rolling")],
  longShort: [t("Exposure"), t("Legs and exposure")],
  trades: [t("Trades"), t("Positions")],
  orders: [t("Orders")],
  account: [t("Account")],
  sectors: [t("Sectors and stocks")],
  instruments: [t("Instruments")],
  style: [t("Benchmark regression exposure")],
  costs: [t("Costs and capacity")],
  crisis: [t("Crisis periods")],
  settings: [t("Settings")],
};

export function ResultsView({
  api,
  run,
  cell,
  cellLabel,
  view,
  section,
  onSection,
  onStar,
  onNotebook,
  onOrder,
  onTrade,
  onDrawdown,
  onUse,
  byYear,
  byYearBusy,
  onRunByYear,
  costSensitivity,
  costSensitivityBusy,
  onRunCostSensitivity,
  monteCarlo,
  monteCarloBusy,
  onRunMonteCarlo,
  compare,
  multi,
  picker,
  onWork,
  parameters,
  pending,
}: {
  parameters?: Parameter[];
  pending?: boolean;
  api: StrategyApi;
  run: StrategyRun;
  cell?: number | null;
  cellLabel?: string | null;
  view: ResultsViewData | null;
  section: string | undefined;
  onSection(id: string): void;
  onStar?(): void;
  onNotebook?(): void;
  compare?: ReactNode;
  multi?: boolean;
  picker?: ReactNode;
  onWork?(): void;
  onOrder?(order: Record<string, any>): void;
  onTrade?(id: number): void;
  onDrawdown?(span: Stretch): void;
  onUse?(): void;
  byYear?: ByYearResult | null;
  byYearBusy?: boolean;
  onRunByYear?(): void;
  costSensitivity?: CostSensitivityResult | null;
  costSensitivityBusy?: boolean;
  onRunCostSensitivity?(): void;
  monteCarlo?: MonteCarloResult | null;
  monteCarloBusy?: boolean;
  onRunMonteCarlo?(): void;
}) {
  const latest = useRef({onOrder, onTrade, onDrawdown, onUse, onRunByYear, onRunCostSensitivity, onRunMonteCarlo});
  latest.current = {onOrder, onTrade, onDrawdown, onUse, onRunByYear, onRunCostSensitivity, onRunMonteCarlo};
  const actions = useMemo<SectionActions>(() => ({
    onOrder: onOrder && (order => latest.current.onOrder?.(order)),
    onTrade: onTrade && (id => latest.current.onTrade?.(id)),
    onUse: onUse && (() => latest.current.onUse?.()),
    onDrawdown: onDrawdown && (span => latest.current.onDrawdown?.(span)),
    onRunByYear: onRunByYear && (() => latest.current.onRunByYear?.()),
    onRunCostSensitivity: onRunCostSensitivity && (() => latest.current.onRunCostSensitivity?.()),
    onRunMonteCarlo: onRunMonteCarlo && (() => latest.current.onRunMonteCarlo?.()),
  }), [!!onOrder, !!onTrade, !!onUse, !!onDrawdown, !!onRunByYear, !!onRunCostSensitivity, !!onRunMonteCarlo]);

  if (view === null) return <div className="qx-results"><p className="fx-empty">{t("Reading the results…")}</p></div>;

  const titled = (item: {id: string; title: string}) => sectionTitle(item, multi);
  const lh = lookaheadText(view.lookaheadBadge ?? run.lookaheadBadge);
  const resolvedCellLabel = cellLabel
    ?? run.cellLabel
    ?? (cell != null && Array.isArray((run.sweepSummary as {axes?: unknown[]} | null | undefined)?.axes)
      ? ((run.sweepSummary as {axes: {name: string}[]}).axes)
          .map(axis => {
            const param = (parameters ?? []).find(item => item.name === axis.name);
            const val = run.settings.params[axis.name];
            return val !== undefined ? `${param?.label || axis.name} ${String(val)}` : "";
          })
          .filter(Boolean)
          .join(" · ")
      : null);

  const items = view.toc.map(item => ({value: item.id, label: titled(item)}));
  return <Report key={JSON.stringify([run.id, cell])} section={section} onSection={onSection}
    items={items} busy={pending} header={
      <header className="qx-rhead">
        {onWork && <TxButton size="sm" variant="quiet" onClick={onWork}><TxIcon name="arrow-left" />{t("Work")}</TxButton>}
        {picker ?? <b>#{run.number}</b>}
        <ReviewRunButton runId={run.id} state={run.state} />
        {cell != null && !picker && <span className="fx-t3">{resolvedCellLabel || t("Combination #{cell}", { cell })}</span>}
        <span className="fx-t3 qw-run-time">{run.createdAt ? when(run.createdAt) : ""}</span>
        {run.settings.data.since && (
          <span className="fx-t3 qx-per" title={run.settings.data.since + " – " + (run.dataTo ?? run.settings.data.until)}>
            {dataToText(run.settings.data.since)} – {dataToText(run.dataTo ?? run.settings.data.until)}
          </span>
        )}
        {lh && <span className={(view.lookaheadBadge ?? run.lookaheadBadge)?.status === "mismatch" || (view.lookaheadBadge ?? run.lookaheadBadge)?.status === "leak_detected" ? "qx-warn" : "fx-t3"}>{lh}</span>}
        {compare}
        <span className="tx-spacer" />
        {onNotebook && <TxButton size="sm" variant="quiet" onClick={onNotebook}>{t("Notebook")}</TxButton>}
        {onStar && <TxButton size="sm" variant="quiet" aria-pressed={run.starred} onClick={onStar}
          title={run.starred ? t("★ Kept") : t("☆ Keep")} aria-label={run.starred ? t("★ Kept") : t("☆ Keep")}>
          <TxIcon name="star" /><span className="qw-keep-label">{run.starred ? t("Kept") : t("Keep")}</span>
        </TxButton>}
      </header>
    }>
      <div className="qx-results qx-rsecs">
        <Sections
          api={api}
          run={run}
          cell={cell}
          view={view}
          multi={multi}
          parameters={parameters}
          byYear={byYear}
          byYearBusy={byYearBusy}
          costSensitivity={costSensitivity}
          costSensitivityBusy={costSensitivityBusy}
          monteCarlo={monteCarlo}
          monteCarloBusy={monteCarloBusy}
          actions={actions}
        />
      </div>
  </Report>;
}

interface SectionActions {
  onOrder?(order: Record<string, any>): void;
  onTrade?(id: number): void;
  onUse?(): void;
  onDrawdown?(span: Stretch): void;
  onRunByYear?(): void;
  onRunCostSensitivity?(): void;
  onRunMonteCarlo?(): void;
}
const sectionTitle = (item: {id: string; title: string}, multi?: boolean) =>
  (multi ? SECTION_TITLES[item.id]?.[1] : undefined) ?? SECTION_TITLES[item.id]?.[0] ?? item.title;

const Sections = memo(function Sections({
  api,
  run,
  cell,
  view,
  multi,
  parameters,
  byYear,
  byYearBusy,
  costSensitivity,
  costSensitivityBusy,
  monteCarlo,
  monteCarloBusy,
  actions,
}: {
  api: StrategyApi;
  run: StrategyRun;
  cell?: number | null;
  view: ResultsViewData;
  multi?: boolean;
  parameters?: Parameter[];
  byYear?: ByYearResult | null;
  byYearBusy?: boolean;
  costSensitivity?: CostSensitivityResult | null;
  costSensitivityBusy?: boolean;
  monteCarlo?: MonteCarloResult | null;
  monteCarloBusy?: boolean;
  actions: SectionActions;
}) {
  const {onOrder, onTrade, onUse, onDrawdown, onRunByYear, onRunCostSensitivity, onRunMonteCarlo} = actions;
  const sections = view.sections, missing = view.missing;
  const titled = (item: {id: string; title: string}) => sectionTitle(item, multi);

  const projection = view.reportProjection ?? view.work?.reportProjection ?? null;
  const body = (id: string): ReactNode => {
    const data = sections[id];
    if (data === undefined) return <Why text={missing[id] ?? t("This section was not built")} />;
    switch (id) {
      case "summary": return <Summary data={data} run={run} work={view.work} compared={view.compared} />;
      case "equity": return <EquitySection data={data} missing={missing} title={titled({id, title: ""})} onDrawdown={onDrawdown} multi={multi} />;
      case "periods": return <Periods data={data} byYear={byYear} byYearBusy={byYearBusy} onRunByYear={onRunByYear} onPeriod={onDrawdown} multi={multi} />;
      case "rolling": return <Rolling data={data} bench={sections.summary?.benchmarkLabel ?? sections.periods?.benchmarkLabel} />;
      case "longShort": return <LongShort data={data} multi={multi} />;
      case "trades": return <TradesSection data={data} monteCarlo={monteCarlo} monteCarloBusy={monteCarloBusy} onRunMonteCarlo={onRunMonteCarlo} onTrade={onTrade} multi={multi} compared={view.compared} />;
      case "orders": return <OrdersSection api={api} runId={run.id} cell={cell} counts={data.counts ?? {}} onOrder={onOrder} />;
      case "account": return <AccountSection data={data} />;
      case "sectors": return <SectorsSection data={data} />;
      case "instruments": return <InstrumentsSection data={data} projection={projection} />;
      case "style": return <StyleSection data={data} />;
      case "costs": return <CostsSection data={data} projection={projection} sensitivity={costSensitivity} sensitivityBusy={costSensitivityBusy} onRunSensitivity={onRunCostSensitivity} />;
      case "crisis": return <CrisisSection data={data} run={run} bench={sections.summary?.benchmarkLabel ?? sections.periods?.benchmarkLabel} />;
      case "settings": return <SettingsSection data={data} run={run} parameters={parameters} onUse={onUse} />;
      default: return null;
    }
  };

  return <>
    {view.toc.map(item => (
      <section key={item.id} data-report-section={item.id} className="qx-section" aria-label={titled(item)}>
        {item.id !== "summary" && item.id !== "equity" && item.id !== "trades" && (
          <TxRegionHead
            title={titled(item)}
            sub={
              item.id === "longShort" ? (multi ? undefined : t("share of equity, daily"))
                : item.id === "rolling" && sections.rolling?.window ? t("{days}-day window", { days: sections.rolling.window })
                  : item.id === "settings" ? t("of #{number}", { number: run.number })
                    : undefined
            }
          />
        )}
        {body(item.id)}
      </section>
    ))}
    {Object.keys(view.figuresFailed).length > 0 && (
      <section className="qx-section">
        <h3>{t("Charts that could not be drawn")}</h3>
        {Object.entries(view.figuresFailed).map(([key, why]) => <Why key={key} text={`${key}: ${why}`} />)}
      </section>
    )}
  </>;
});
