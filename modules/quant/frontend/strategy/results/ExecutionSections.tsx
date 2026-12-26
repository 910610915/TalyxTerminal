/* Strategy Results execution sections: Trades & Monte Carlo, Orders & Fills, Account & Ledger. */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxSegmented } from "@talyx/sdk";
import { t } from "../../i18n";
import { nf, pc, pct, sgn, toneClass } from "../../shared/format";
import { useReportVisit } from "../../shared/Report";
import type { FillRow, LedgerRow, MonteCarloResult, StrategyApi } from "../api";
import { exitLabel, utcStamp } from "../TradesTable";
import { Block, Fig, Grid, Sec, formatOrderPrice, num, sgnCell, type ComparedRun } from "./shared";

function EntryTagBreakdown({ rows }: { rows: any[] }) {
  return (
    <Block title={t("By entry tag")}>
      <Grid
        head={[t("Entry tag"), t("Trades"), t("Net P&L"), t("Win rate"), t("Bars held"), t("Average MAE"), t("Average MFE")]}
        left={[0]}
        rows={rows.map(item => [
          item.tag === "(untagged)" ? t("Untagged") : item.tag,
          item.trades,
          sgnCell(item.pnl, 0),
          pct(item.winRate, 0),
          num(item.averageBars, 1),
          item.averageMae == null ? "—" : pc(item.averageMae, 2),
          item.averageMfe == null ? "—" : pc(item.averageMfe, 2),
        ])}
      />
    </Block>
  );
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
  const win = (value: { pnl: number; trade: number } | undefined, own = false): ReactNode =>
    value ? (
      <>
        {money(value.pnl)}{" "}
        {onTrade && own ? (
          <TxButton variant="quiet" size="sm" title={t("Show this trade on Work")} onClick={() => onTrade(value.trade)}>#{value.trade}</TxButton>
        ) : (
          <span className="fx-t3">#{value.trade}</span>
        )}
      </>
    ) : "—";
  const cells = (show: (stats: any) => ReactNode): ReactNode[] => [
    show(split.all ?? {}),
    show(split.long ?? {}),
    show(split.short ?? {}),
    ...compared.map(other => show(other.tradeStats ?? {})),
  ];
  const stat = (key: string, show: (value: any) => ReactNode) => (stats: any) => (stats?.[key] == null ? "—" : show(stats[key]));
  const row = (label: string, show: (stats: any) => ReactNode): ReactNode[] => [label, ...cells(show)];

  return (
    <>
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
      {Array.isArray(data.byEntryTag) && data.byEntryTag.length > 0 && <EntryTagBreakdown rows={data.byEntryTag} />}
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
    </>
  );
}

function FillsTable({ api, runId, cell, multi }: { api: StrategyApi; runId: string; cell?: number | null; multi?: boolean }) {
  const [rows, setRows] = useState<FillRow[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const load = (offset: number, seq: number) =>
    api.fills(runId, { offset, limit: 500, cell }).then(page => {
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
    const seq = ++seqRef.current;
    setError(null);
    setRows([]);
    setTotal(null);
    setNext(null);
    void load(0, seq);
    return () => { seqRef.current++; };
  }, [runId, cell]);

  const sideText = (side: string) => {
    const low = side.toLowerCase();
    return low === "buy" ? t("Buy") : low === "sell" ? t("Sell") : side;
  };

  return (
    <>
      {error && <p className="fx-empty" role="alert">{error}</p>}
      {total === 0 && !error ? (
        <p className="fx-t3">{t("No fills recorded")}</p>
      ) : (
        <div className="fx-rtable" aria-busy={total === null && !error}>
          <table className="fx-g" aria-label={t("Fills")}>
            <thead>
              <tr>
                <th className="l">{t("Time, UTC")}</th>
                {multi && <th className="l">{t("Symbol")}</th>}
                <th className="l">{t("Side")}</th>
                <th>{t("Price")}</th>
                <th>{t("Qty")}</th>
                <th>{t("Fees")}</th>
                <th>{t.c("trading costs", "Spread")}</th>
                <th>{t("Impact")}</th>
                <th className="l">{t("Tag")}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, idx) => (
                <tr key={row.fillId || idx}>
                  <td className="l">{utcStamp(row.time)}</td>
                  {multi && <td className="l">{row.instrument}</td>}
                  <td className="l">{sideText(row.side)}</td>
                  <td>{row.price == null ? "—" : formatOrderPrice(row.price)}</td>
                  <td>{num(row.quantity, 4)}</td>
                  <td>{num(row.fee, 2)}</td>
                  <td>{num(row.spread, 2)}</td>
                  <td>{num(row.impact, 2)}</td>
                  <td className="l">{row.tag ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {next !== null && <TxButton variant="quiet" size="sm" onClick={() => void load(next, seqRef.current)}>{t("Load more")}</TxButton>}
    </>
  );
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

export function OrdersSection({
  api,
  runId,
  cell,
  counts,
  rejectedByReason,
  multi,
  onOrder,
}: {
  api: StrategyApi;
  runId: string;
  cell?: number | null;
  counts: Record<string, number>;
  rejectedByReason?: { reason: string; count: number }[];
  multi?: boolean;
  onOrder?(order: Record<string, any>): void;
}) {
  const orders = useReportVisit<HTMLDivElement>();
  const [viewTab, setViewTab] = useState<"orders" | "fills">("orders");
  const [inspected, setInspected] = useState<number | string | null>(null);
  const [status, setStatus] = useState("All");
  const all = Object.values(counts).reduce((sum, value) => sum + value, 0);
  const statuses = ["All", ...Object.keys(counts)];
  const [rows, setRows] = useState<Record<string, any>[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const load = (offset: number, seq: number) =>
    api.orders(runId, { status, offset, limit: 500, cell }).then(page => {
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
    if (!orders.visited || viewTab !== "orders") return;
    const seq = ++seqRef.current;
    setError(null);
    setRows([]);
    setTotal(null);
    setNext(null);
    void load(0, seq);
    return () => { seqRef.current++; };
  }, [runId, status, cell, orders.visited, viewTab]);

  const sideLabel = (side: unknown) => (side === "Buy" ? t("Buy") : side === "Sell" ? t("Sell") : String(side ?? ""));
  const hasFillsApi = typeof api.fills === "function";

  return (
    <>
      <div className="qx-tfilters">
        {hasFillsApi && (
          <TxSegmented
            label={t("Orders view")}
            size="sm"
            value={viewTab}
            options={[
              { value: "orders", label: t("Orders") },
              { value: "fills", label: t("Fills") },
            ]}
            onChange={val => setViewTab(val as "orders" | "fills")}
          />
        )}
        {viewTab === "orders" && (
          <TxSegmented
            label={t("Order status")}
            size="sm"
            value={status}
            options={statuses.map(value => ({ value, label: `${ORDER_STATES[value] ?? value} ${value === "All" ? all : counts[value]}` }))}
            onChange={setStatus}
          />
        )}
        <span className="tx-spacer" />
        {viewTab === "orders" && (
          <span className="fx-t3">{total != null ? t("{total} of {all} orders", { total, all }) : !error && t("Loading…")}</span>
        )}
      </div>
      {viewTab === "fills" && hasFillsApi ? (
        <FillsTable api={api} runId={runId} cell={cell} multi={multi} />
      ) : (
        <>
          {Array.isArray(rejectedByReason) && rejectedByReason.length > 0 && (
            <div className="qx-reject-summary" aria-label={t("Rejected by reason")}>
              <span className="fx-t3">{t("Rejected by reason")}</span>
              {rejectedByReason.map((item, idx) => (
                <span key={`${item.reason}-${idx}`} className="qx-reject-item">
                  <span>{item.reason}</span>
                  <span className="tx-num fx-t3">{nf(item.count, 0)}</span>
                </span>
              ))}
            </div>
          )}
          {error && <p className="fx-empty" role="alert">{error}</p>}
          <div
            ref={orders.ref}
            className="fx-rtable"
            aria-busy={total === null && !error}
            style={total === null && !error ? { minHeight: 28 + Math.min(10, status === "All" ? all : counts[status]) * 26 } : undefined}
          >
            <table className="fx-g" aria-label={t("Orders")}>
              <thead>
                <tr>
                  <th className="l">{t("Placed, UTC")}</th>
                  {multi && <th className="l">{t("Symbol")}</th>}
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
                    {multi && <td className="l">{row.symbol ?? row.instrument ?? ""}</td>}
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
        </>
      )}
    </>
  );
}

function LedgerTable({ api, runId, cell }: { api: StrategyApi; runId: string; cell?: number | null }) {
  const [rows, setRows] = useState<LedgerRow[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);

  const load = (offset: number, seq: number) =>
    api.ledger(runId, { offset, limit: 500, cell }).then(page => {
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
    const seq = ++seqRef.current;
    setError(null);
    setRows([]);
    setTotal(null);
    setNext(null);
    void load(0, seq);
    return () => { seqRef.current++; };
  }, [runId, cell]);

  return (
    <>
      {error && <p className="fx-empty" role="alert">{error}</p>}
      {total === 0 && !error ? (
        <p className="fx-t3">{t("No ledger entries")}</p>
      ) : (
        <div className="fx-rtable" aria-busy={total === null && !error}>
          <table className="fx-g" aria-label={t("Ledger")}>
            <thead>
              <tr>
                <th className="l">{t("Time, UTC")}</th>
                <th className="l">{t("Symbol")}</th>
                <th className="l">{t("Kind")}</th>
                <th>{t("Amount")}</th>
                <th className="l">{t("Currency")}</th>
                <th>{t("Rate")}</th>
                <th className="l">{t("Detail")}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, idx) => (
                <tr key={idx}>
                  <td className="l">{utcStamp(row.time)}</td>
                  <td className="l">{row.instrument ?? "—"}</td>
                  <td className="l">{row.kind}</td>
                  <td className={toneClass(row.amount)}>{sgnCell(row.amount, 2)}</td>
                  <td className="l">{row.currency ?? ""}</td>
                  <td>{row.rate == null ? "—" : nf(row.rate, 6)}</td>
                  <td className="l">{row.detail ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {next !== null && <TxButton variant="quiet" size="sm" onClick={() => void load(next, seqRef.current)}>{t("Load more")}</TxButton>}
    </>
  );
}

export function AccountSection({
  data,
  api,
  runId,
  cell,
}: {
  data: any;
  api?: StrategyApi;
  runId?: string;
  cell?: number | null;
}) {
  const [viewTab, setViewTab] = useState<"overview" | "ledger">("overview");
  const events = (data.marginEvents ?? []) as { time: number; event: string; detail: string }[];
  const minMargin = typeof data.minMarginLevelPct === "number" && Number.isFinite(data.minMarginLevelPct) ? data.minMarginLevelPct : null;
  const hasLedgerApi = Boolean(api && runId && typeof api.ledger === "function");

  return (
    <>
      {(hasLedgerApi || minMargin != null) && (
        <div className="qx-tfilters">
          {hasLedgerApi && (
            <TxSegmented
              label={t("Account view")}
              size="sm"
              value={viewTab}
              options={[
                { value: "overview", label: t("Overview") },
                { value: "ledger", label: t("Ledger") },
              ]}
              onChange={val => setViewTab(val as "overview" | "ledger")}
            />
          )}
          <span className="tx-spacer" />
          {minMargin != null && (
            <span className="qx-account-metric">
              <span className="fx-t3">{t("Min margin level")}</span>
              <span className="tx-num">{`${nf(minMargin, 1)}%`}</span>
            </span>
          )}
        </div>
      )}
      {viewTab === "ledger" && api && runId ? (
        <LedgerTable api={api} runId={runId} cell={cell} />
      ) : (
        <>
          <Fig fig={data.figures?.balance} label={t("Balance and margin")} />
          {events.length ? (
            <Block title={t("Margin events")}>
              <Grid head={[t("Time, UTC"), t("Event"), t("Detail")]} left={[0, 1, 2]} rows={events.map(row => [utcStamp(row.time), row.event, row.detail])} />
            </Block>
          ) : (
            <p className="fx-t3">{t("No margin events")}</p>
          )}
        </>
      )}
    </>
  );
}
