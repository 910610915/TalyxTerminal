/* Strategy Results overview & time-series sections: Summary, Equity, Periods, Rolling, LongShort, Crisis. */
import type { ReactNode } from "react";
import { intlLocale, TxButton, TxIcon } from "@talyx/sdk";
import { t } from "../../i18n";
import { mdy, nf, pc, pct, sgn, toneClass, toneClassFor } from "../../shared/format";
import { StatutoryLagNoticeLine } from "../../shared/FundamentalsControls";
import { TxRegionHead } from "../../ui";
import {
  normalizeIntradayMetrics,
  type ByYearResult,
  type Figure,
  type StrategyRun,
  type StrategyWork,
} from "../api";
import { benchNames } from "../Work";
import { Block, Fig, Grid, Sec, Why, dataToText, day, num, sgnCell, type ComparedRun, type Stretch } from "./shared";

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
const rowName = (name: string) => (name === "CVaR (95%)" ? "Daily CVaR 95%" : name);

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

const toned = (name: string, value: number | null | undefined): ReactNode => {
  if (value == null) return "—";
  const shown = showRow(name, value);
  if (!["Total return", "CAGR", "Best day", "Worst day"].includes(rowName(name))) return shown;
  const cls = typeof shown === "string" ? toneClassFor(value, shown) : toneClass(value);
  return <span className={cls}>{shown}</span>;
};

export function Summary({
  data,
  run,
  work,
  compared = [],
  onJumpSection,
}: {
  data: any;
  run?: StrategyRun;
  work?: StrategyWork | null;
  compared?: ComparedRun[];
  onJumpSection?(id: string): void;
}) {
  const rows = (data.returnStatistics ?? []) as { name: string; run: number | null; benchmark: number | null }[];
  const tiles = data.tiles ?? {};
  const against = data.againstBenchmark ?? {};
  const names = benchNames(data.benchmarkLabel);
  const bench = names.short;
  const first = compared[0];
  const period = run?.settings.data.since ? `${dataToText(run.settings.data.since)} – ${dataToText(run.dataTo ?? run.settings.data.until)}, ` : "";
  const rawRate = data.riskFree?.label;
  const rate = !rawRate || rawRate === "zero"
    ? t("zero")
    : rawRate === "USD 13-week T-bill (^IRX)"
      ? t("USD 13-week T-bill (^IRX)")
      : rawRate === "13-week T-bill" || rawRate === "13-week T-bill (^IRX)"
        ? t("USD 13-week T-bill (^IRX)")
        : rawRate;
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
  const hedgedAmbiguityRaw = work?.assumptions?.hedgedOhlcAmbiguity ?? data.assumptions?.hedgedOhlcAmbiguity;
  const hedgedAmbiguityCount = typeof hedgedAmbiguityRaw === "number" && hedgedAmbiguityRaw > 0 ? hedgedAmbiguityRaw : 0;
  const rejectedCount = Number(tiles.rejected ?? run?.stats?.rejected ?? 0);

  return (
    <>
      <Sec
        title={t("Summary")}
        sub={data.annualization === 365
          ? t("{period}annualized over {days} days, risk-free {rate}, benchmark {benchmark}", { period, days: data.annualization, rate, benchmark: names.long })
          : t("{period}annualized over {days} trading days, risk-free {rate}, benchmark {benchmark}", { period, days: data.annualization ?? 252, rate, benchmark: names.long })}
      >
        {shortSample && <div className="qx-differs"><span>{shortNotice}</span></div>}
        <StatutoryLagNoticeLine notice={data.fundamentalsNotice} />
        {rejectedCount > 0 && (
          <div className="qx-differs">
            <span className="fx-attn">
              {rejectedCount === 1
                ? t("1 order rejected")
                : t("{count} orders rejected", { count: nf(rejectedCount, 0) })}
            </span>
            {onJumpSection && (
              <TxButton size="sm" variant="quiet" onClick={() => onJumpSection("orders")}>
                {t("View orders")}
              </TxButton>
            )}
          </div>
        )}
        {hedgedAmbiguityCount > 0 && (
          <div className="qx-differs">
            <span className="fx-attn">
              {t("Pure OHLC mode encountered {count} bars with simultaneous long & short positions; switch to lower-timeframe magnifier or real ticks for exact fill ordering.", { count: hedgedAmbiguityCount })}
            </span>
          </div>
        )}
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
                  other.stats && name === t("Win rate") && other.stats.winRate != null
                    ? show(other.stats.winRate)
                    : other.stats && name === t("Profit factor") && other.stats.profitFactor != null
                      ? show(other.stats.profitFactor)
                      : ""),
              ]),
            ]}
          />
        </Sec>
        <Sec title={t("Against {long}", { long: names.long })}>
          <Grid
            head={["", label, ...compared.map(item => item.label)]}
            rows={[
              [t("Alpha, a year"), against.alpha == null ? "—" : <span key="a" className={toneClass(against.alpha)}>{pc(against.alpha, 1)}</span>, ...compared.map(other => (other.against?.alpha == null ? "—" : pc(other.against.alpha, 1)))],
              [t("Beta to {benchmark}", { benchmark: bench.replace(/ hold$/, "") }), num(against.beta, 2), ...compared.map(other => num(other.against?.beta, 2))],
              [t("Correlation"), num(against.correlation, 2), ...compared.map(other => num(other.against?.correlation, 2))],
              [t("Tracking error"), against.trackingError == null ? "—" : pct(against.trackingError, 1), ...compared.map(other => (other.against?.trackingError == null ? "—" : pct(other.against.trackingError, 1)))],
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
    </>
  );
}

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
  return (
    <>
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
    </>
  );
}

/** Monthly return heat intensity bucket (1-5) + direction for CSS color-mix with --tx-up/--tx-down. */
function heatAttrs(value: number, top: number): { "data-heat"?: string; "data-tone"?: string } {
  if (Math.abs(value) < 5e-5) return {};
  const level = Math.max(1, Math.min(5, Math.ceil((Math.abs(value) / (top || 1)) * 5)));
  return { "data-heat": String(level), "data-tone": value >= 0 ? "up" : "down" };
}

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
  const months = Array.from({ length: 12 }, (_, month) =>
    new Date(Date.UTC(2000, month, 1)).toLocaleDateString(intlLocale(), { month: "short", timeZone: "UTC" }),
  );
  const what = multi ? "rebalances" : "trades";
  const go = (label: string, from: number, to: number) => onPeriod?.({ label, from, to: to - 1 });
  const cell = (text: string, title: string, label: string, from: number, to: number) =>
    onPeriod ? (
      <TxButton variant="quiet" size="sm" className="qx-cellgo" title={t("{title}: show the {what}", { title, what })} onClick={() => go(label, from, to)}>
        {text}
      </TxButton>
    ) : text;
  const table = (data.table ?? []) as { year: number; months: (number | null)[]; total: number | null; benchmark: number | null }[];
  const top = Math.max(0, ...table.flatMap(row => row.months.map(value => Math.abs(value ?? 0))));

  return (
    <>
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
    </>
  );
}

export function Rolling({ data, bench }: { data: any; bench?: string | null }) {
  if (data.longerThanRun) return <Why text={t("Window longer than the run")} />;
  const panes: [string, Figure | null | undefined, string][] = [
    [t("Sharpe"), data.figures?.sharpe, t("Rolling Sharpe")],
    [t("Beta to {benchmark}", { benchmark: benchNames(bench).short.replace(/ hold$/, "") }), data.figures?.beta, t("Rolling beta")],
    [t("Volatility"), data.figures?.volatility, t("Rolling volatility")],
  ];
  return (
    <div className="qx-grid3">
      {panes.map(([title, fig, label]) => (
        <div key={label} className="qx-pane">
          <h4>{title}</h4>
          <Fig fig={fig} label={label} size="s" />
        </div>
      ))}
    </div>
  );
}

export function LongShort({ data, multi }: { data: any; multi?: boolean }) {
  const exposure = <div className="qx-pane"><h4>{t("Gross and net exposure")}</h4><Fig fig={data.figures?.exposure} label={t("Exposure")} size="s" /></div>;
  const turnover = <div className="qx-pane"><h4>{t("Turnover")}</h4><Fig fig={data.figures?.turnover} label={t("Turnover")} size="s" /></div>;
  if (!multi) return <div className="qx-grid2">{exposure}{turnover}</div>;
  return (
    <>
      <div className="qx-grid2">
        <div className="qx-pane"><h4>{t("Each leg against the market")}</h4><Fig fig={data.figures?.legs} label={t("Legs")} size="s" /></div>
        {exposure}
      </div>
      <div className="qx-grid1">{turnover}</div>
    </>
  );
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
  "2015 A-share deleveraging": t("2015 A-share deleveraging"),
  "2018 trade war sell-off": t("2018 trade war sell-off"),
  "2022 Shanghai lockdown": t("2022 Shanghai lockdown"),
  "2024 small-cap liquidity shock": t("2024 small-cap liquidity shock"),
  "2021-2022 China tech & rate shock": t("2021-2022 China tech & rate shock"),
  "2022 semiconductor & rate sell-off": t("2022 semiconductor & rate sell-off"),
  "2022 global rate hikes": t("2022 global rate hikes"),
};

export function CrisisSection({ data, run, bench }: { data: any; run?: StrategyRun; bench?: string | null }) {
  const rows = ((data.periods ?? []) as any[]).filter(row => row.covered);
  if (!rows.length) return <Why text={t("None inside this run's period")} />;
  return (
    <Grid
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
    />
  );
}
