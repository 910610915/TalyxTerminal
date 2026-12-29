/* Strategy Results attribution & cost sections: Sectors, Instruments, Style (benchmark regression), Costs & Capacity. */
import { TxButton } from "@talyx/sdk";
import { t } from "../../i18n";
import { nf, pc, pct, toneClass } from "../../shared/format";
import type { CostSensitivityResult, ReportProjection } from "../api";
import { benchNames } from "../Work";
import { Block, Fig, Grid, Sec, Why, num, sgnCell } from "./shared";

export function SectorsSection({ data }: { data: any }) {
  const sectors = (data.sectors ?? []) as { sector: string; net: number; gross: number; costs: number; names: number }[];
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
  return (
    <>
      {data.account?.marginInterest > 0 && <p>{t("Account margin interest")} · {nf(data.account.marginInterest, 2)}</p>}
      {sectors.length > 0 && (
        <Block title={t("By sector")}>
          <Grid head={[t("Sector"), t("Net"), t("Gross"), t("Costs"), t("Names")]} rows={sectors.map(row => [row.sector ?? t("Sector unavailable"), sgnCell(row.net, 2), num(row.gross, 2), num(row.costs, 2), row.names])} />
        </Block>
      )}
      {rank(t("Most made"), data.mostMade ?? [])}
      {rank(t("Most lost"), data.mostLost ?? [])}
    </>
  );
}

const INSTRUMENT_COST_COLUMNS = [
  { key: "fees", label: () => t("Fees") },
  { key: "tax", label: () => t("Tax") },
  { key: "spread", label: () => t.c("trading costs", "Spread") },
  { key: "impact", label: () => t("Impact") },
  { key: "funding", label: () => t("Funding") },
  { key: "swap", label: () => t("Swap") },
  { key: "borrow", label: () => t("Borrow") },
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

export function InstrumentsSection({ data, projection }: { data: any; projection?: ReportProjection | null }) {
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
  return (
    <>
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
    </>
  );
}

/** Benchmark regression exposure ONLY — zero 5 empty financial stubs. */
export function StyleSection({ data }: { data: any }) {
  const exposures = (data.exposures ?? []) as { style: string; exposure: number | null; contribution: number | null }[];
  if (!exposures.length && data.specific == null) {
    return <Why text={t("No benchmark series was available for regression exposure.")} />;
  }
  const exposureName = (raw: string): string => {
    const m = /^Benchmark regression exposure \((.+)\)$/.exec(raw);
    return m ? `${t("Benchmark regression exposure")} (${benchNames(m[1]).short})` : raw;
  };
  return (
    <Grid
      head={[t("Component"), t("Exposure (beta)"), t("Contribution a year")]}
      left={[0]}
      rows={[
        ...exposures.map(row => [exposureName(row.style), num(row.exposure, 2), row.contribution == null ? "—" : pc(row.contribution, 1)]),
        [t("Residual (alpha)"), "", data.specific == null ? "—" : pc(data.specific, 1)],
      ]}
    />
  );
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
  const allRows = (data.breakdown ?? []) as { name: string; amount: number; shareOfGross: number | null; shareOfCapital: number | null; off?: boolean }[];
  const allowedCostRows = projection?.costRows?.length ? new Set(projection.costRows) : null;
  const rows = allowedCostRows
    ? allRows.filter(row => row.name === "Gross P&L" || row.name === "Net P&L" || allowedCostRows.has(row.name) || Math.abs(row.amount ?? 0) > 1e-9)
    : allRows;
  const top = Math.max(...rows.map(row => Math.abs(row.amount ?? 0)), 1e-9);
  const isTotal = (name: string) => name === "Gross P&L" || name === "Net P&L";

  const sensitivityTooltip = (() => {
    const scaled = projection?.hasTax
      ? t("commissions, tax, spread, slippage and impact")
      : t("commissions, spread, slippage and impact");
    const fixedParts: string[] = [];
    if (projection?.hasBorrow || projection?.hasMargin) fixedParts.push(t("interest"));
    if (projection?.hasFunding) fixedParts.push(t("funding rates"));
    if (projection?.hasSwap) fixedParts.push(t("overnight swap"));
    if (fixedParts.length === 0) {
      return t("Multiples scale {scaled}.", { scaled });
    }
    return t("Multiples scale {scaled} ({fixed} unchanged).", {
      scaled,
      fixed: fixedParts.join(", "),
    });
  })();

  return (
    <>
      <Sec title={t("From gross to net")} sub={data.currency || undefined}>
        <div className="qx-bars" role="table" aria-label={t("From gross to net")}>
          {rows.map(row => (
            <div key={row.name} className="qx-barrow" role="row" data-total={isTotal(row.name) ? "" : undefined}>
              <span>{COST_ROW_LABELS[row.name] ?? row.name}</span>
              <span className="qx-bartrack">
                <i style={{ width: `${Math.max((Math.abs(row.amount ?? 0) / top) * 100, row.amount ? 1 : 0)}%` }} data-kind={isTotal(row.name) ? "total" : "cost"} />
              </span>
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
        <span title={sensitivityTooltip}>{t("Cost multiples & capital capacity sensitivity")}</span>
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
    </>
  );
}
