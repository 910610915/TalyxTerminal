/* Strategy Work summary strip: 6 key numbers with optional comparison delta,
   plain-text neutral lookahead status, and warnings. Zero Checks, zero Holdout. */
import { t } from "../i18n";
import type { ReactNode } from "react";
import { TxKeyNumbers, txDelta, type TxKeyNumber } from "@talyx/sdk";
import { mdy, nf, pc, pct, pp, secondsText, sgn } from "../shared/format";
import type { LookaheadBadge, Stats, StrategyWork } from "./api";

const sign = (value: number, digits: number) => (value > 0 ? "+" : value < 0 ? "−" : "") + nf(Math.abs(value), digits);

export function costsText(value: number): string {
  if (Math.abs(value) < 5e-7) return "0.0%";
  const digits = Math.abs(value) < 0.001 ? 2 : 1;
  const shown = pct(Math.abs(value), digits);
  if (!/[1-9]/.test(shown)) return shown;
  return (value > 0 ? "−" : "+") + shown;
}

export function benchNames(label: string | null | undefined): {short: string; long: string} {
  const text = label ?? "";
  const held = /^(.+?) hold$/.exec(text);
  if (!held) return {short: text || t("Benchmark"), long: text || t("Benchmark")};
  const base = held[1].split(/[/:\s]/)[0];
  return {short: t("{name} hold", { name: base }), long: t("{name} buy and hold", { name: base })};
}

function costsTitle(work: StrategyWork): string {
  const costs = work.costs;
  if (!costs.gross) return "";
  return [
    [t("Fees"), costs.fees],
    [t("Tax"), costs.tax ?? 0],
    [t.c("trading costs", "Spread"), costs.spread],
    [t("Impact"), costs.impact],
    [t("Funding"), costs.funding],
    [t("Swap"), costs.swap ?? 0],
    [t("Borrow"), costs.borrow],
  ]
    .filter(([, value]) => Number(value) !== 0)
    .map(([name, value]) => t("{name} {share} of gross", { name, share: pct(Math.abs(Number(value)) / Math.abs(costs.gross), 0) }))
    .join(", ");
}

export function lookaheadText(badge: LookaheadBadge | null | undefined): string | null {
  if (!badge) return null;
  if (badge.status === "clean") return t("Code lookahead: clean");
  if (badge.status === "mismatch" || badge.status === "leak_detected") return t("Code lookahead: mismatch detected");
  return t("Code lookahead: inconclusive");
}

export function keyNumbers(
  work: StrategyWork,
  go: (section: string) => void,
  compared?: {label: string; stats: Stats | null} | null,
): TxKeyNumber[] {
  const stats = work.stats;
  const sub = (a: number | null, b: number | null | undefined) => (a === null || b === null || b === undefined ? null : a - b);
  const delta = (a: number | null, b: number | null | undefined, text: (value: number) => string): ReactNode => {
    if (!compared?.stats) return undefined;
    const diff = sub(a, b);
    if (diff === null || Math.abs(diff) < 5e-7) return undefined;
    return txDelta(text(diff), compared.label);
  };
  const [from, to] = work.span ?? [undefined, undefined];
  const bench = benchNames(work.benchmarkLabel).short;
  const year = work.annualization === 365
    ? t("annualized over {count} days", { count: work.annualization })
    : t("annualized over {count} trading days", { count: work.annualization });
  const dash = <span aria-label={t("not available")}>—</span>;

  return [
    {
      label: "CAGR",
      value: stats.cagr === null ? dash : pc(stats.cagr, 1),
      tone: stats.cagr === null ? undefined : stats.cagr >= 0 ? "up" : "down",
      delta: delta(stats.cagr, compared?.stats?.cagr, value => t("{value} pt", { value: sgn(value * 100, 1) })),
      title: from && to
        ? t("Total {totalReturn}, {from} – {to}", { totalReturn: pc(stats.totalReturn, 1), from: mdy(from), to: mdy(to) })
        : t("Total {totalReturn}", { totalReturn: pc(stats.totalReturn, 1) }),
    },
    {
      label: t("Max drawdown"),
      value: stats.maxDrawdown === null ? dash : pc(stats.maxDrawdown, 1),
      delta: delta(stats.maxDrawdown, compared?.stats?.maxDrawdown, value => t("{value} pt", { value: sgn(value * 100, 1) })),
      onClick: () => go("equity"),
    },
    {
      label: t("Sharpe"),
      value: stats.sharpe === null ? dash : nf(stats.sharpe, 2),
      title: year,
      delta: delta(stats.sharpe, compared?.stats?.sharpe, value => sign(value, 2)),
      onClick: () => go("rolling"),
    },
    {
      label: t("Over {bench}", { bench }),
      value: stats.overBenchmark === null ? dash : pc(stats.overBenchmark, 1),
      tone: stats.overBenchmark === null ? undefined : stats.overBenchmark >= 0 ? "up" : "down",
      delta: delta(stats.overBenchmark, compared?.stats?.overBenchmark, value => t("{value} pt", { value: sgn(value * 100, 1) })),
      title: t("A year: CAGR minus {bench} CAGR", { bench }),
    },
    {
      label: t("Costs, a year"),
      value: stats.costsAYear === null ? dash : costsText(stats.costsAYear),
      delta: delta(stats.costsAYear, compared?.stats?.costsAYear, value => pp(-value, 1)),
      title: costsTitle(work),
      onClick: () => go("costs"),
    },
    {
      label: t("Trades"),
      value: String(stats.trades),
      delta: (moved => (
        <>
          {moved}
          {stats.rejected ? <em>{moved ? t(" · {rejected} rejected", { rejected: stats.rejected }) : t("{rejected} rejected", { rejected: stats.rejected })}</em> : null}
        </>
      ))(delta(stats.trades, compared?.stats?.trades, value => sign(value, 0))),
      onClick: stats.rejected ? () => go("orders") : undefined,
    },
  ];
}

export function KeyNumbersRow({
  work,
  lookahead,
  compared,
  go,
}: {
  work: StrategyWork;
  lookahead?: LookaheadBadge | null;
  compared?: {label: string; stats: Stats | null} | null;
  go(section: string): void;
}) {
  const lhText = lookaheadText(lookahead);
  const sampleNote = work.shortSample
    ? (work.shortSampleNotice || t("Short sample (< 60 days): annualized metrics are less stable."))
    : null;
  return <div className="qx-keys">
    <TxKeyNumbers items={keyNumbers(work, go, compared)} />
    {(lhText || sampleNote || work.warnings.length > 0) && (
      <div className="qx-notes" role="status">
        {lhText && <span className={lookahead?.status === "mismatch" || lookahead?.status === "leak_detected" ? "qx-warn" : undefined}>{lhText}</span>}
        {sampleNote && <span>{sampleNote}</span>}
        {work.warnings.map((note, index) => <span key={index}>{note}</span>)}
      </div>
    )}
  </div>;
}

export { secondsText };
