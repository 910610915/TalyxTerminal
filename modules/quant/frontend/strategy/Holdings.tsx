/* Multi-symbol portfolio tables: rebalances, holdings, and instrument contributions.
   Clicking a symbol row drills down into single-symbol K-line chart.layer_chart. */
import { t } from "../i18n";
import { useEffect, useRef, useState } from "react";
import { TxButton, TxIcon, TxIconButton } from "@talyx/sdk";
import { mdy, nf, pct, toneClass } from "../shared/format";
import type { ContributionRow, Rebalance, StrategyApi, StrategyWork } from "./api";

export function rebalanceRowStatus(
  target: number,
  actual: number | null,
  hasActual: boolean,
  miss: {name: string; reason: string} | undefined,
  skipped: string | null,
): string {
  if (skipped) return skipped;
  if (miss) {
    if (hasActual && actual !== null && Math.abs(actual) > 1e-6 && Math.abs(target - actual) > 1e-4) {
      return t("Partial: {reason}", { reason: miss.reason });
    }
    return t("Not filled: {reason}", { reason: miss.reason });
  }
  if (!hasActual) return target ? "—" : "";
  const held = actual ?? 0;
  if (Math.abs(target - held) > 1e-4) {
    return Math.abs(target) > 1e-4 && Math.abs(held) <= 1e-6 ? t("Unfilled") : t("Partial");
  }
  return Math.abs(target) > 1e-6 || Math.abs(held) > 1e-6 ? t("Filled") : "";
}

export function RebalanceTable({
  api,
  runId,
  cell,
  during,
  onClearDuring,
}: {
  api: StrategyApi;
  runId: string;
  cell?: number | null;
  during?: {n?: number; label?: string; from: number; to: number} | null;
  onClearDuring?(): void;
}) {
  const [rows, setRows] = useState<Rebalance[]>([]);
  const [total, setTotal] = useState(0);
  const [next, setNext] = useState<number | null>(null);
  const [at, setAt] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const seqRef = useRef(0);
  const load = (offset: number, seq: number) =>
    api.rebalances(runId, {offset, limit: 20, cell, ...(during ? {since: during.from, until: during.to} : {})}).then(page => {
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
    setAt(0);
    setError(null);
    void load(0, seq);
  }, [runId, during?.from, during?.to, cell]);
  useEffect(() => {
    if (next !== null && at >= rows.length - 1) void load(next, seqRef.current);
  }, [at, next, rows.length]);

  const row = rows[Math.min(at, rows.length - 1)];
  const spread = row?.values
    ? Math.max(0, ...Object.values(row.values).filter((v): v is number => v != null)) - Math.min(0, ...Object.values(row.values).filter((v): v is number => v != null))
    : 1;
  const digits = spread >= 1 ? 2 : spread >= 0.1 ? 3 : 4;
  const signed = (value: number) => (value > 0 ? "+" : value < 0 ? "−" : "") + nf(Math.abs(value), digits);
  const names = row ? [...new Set([...Object.keys(row.targets), ...Object.keys(row.actual).filter(name => row.actual[name])])] : [];
  const weight = (name: string) => Math.abs(row?.targets[name] || row?.actual[name] || 0);
  names.sort((a, b) => weight(b) - weight(a) || (row?.ranks?.[a] ?? Infinity) - (row?.ranks?.[b] ?? Infinity));
  const hasRank = Boolean(row && Object.keys(row.ranks ?? {}).length);
  const hasActual = Boolean(row && Object.keys(row.actual ?? {}).length > 0);
  const signedWeight = (value: number) => (value < 0 ? "−" : "") + pct(Math.abs(value), 2);

  return <div className="qx-rebalances">
    <div className="qx-tfilters">
      <TxIconButton size="sm" label={t("Earlier rebalance")} icon="chevron" style={{transform: "rotate(180deg)"}} disabled={at <= 0} onClick={() => setAt(at - 1)} />
      <span className="qx-stepday">{row ? mdy(row.at) : "—"}</span>
      <TxIconButton size="sm" label={t("Later rebalance")} icon="chevron" disabled={at >= rows.length - 1} onClick={() => setAt(at + 1)} />
      {during && (
        <TxButton
          size="sm"
          variant="quiet"
          onClick={onClearDuring}
          aria-label={t("Clear {label}", { label: during.label ?? t("drawdown {n}", { n: String(during.n) }) })}
        >
          {during.label ?? t("Drawdown {n}", { n: during.n ?? "" })} <TxIcon name="close" />
        </TxButton>
      )}
      <span className="tx-spacer" />
      <span className="fx-t3">{t("{total} rebalances", { total })}</span>
    </div>
    {error && <p className="fx-empty" role="alert">{error}</p>}
    {row && <div className="fx-rtable">
      <table className="fx-g" aria-label={t("Rebalance")}>
        <thead>
          <tr>
            <th className="l">{t("Name")}</th>
            <th className="l">{t("Side")}</th>
            {hasRank && <><th>{t("Rank")}</th><th>{t.c("portfolio", "Signal")}</th></>}
            <th>{t("Target")}</th>
            {hasActual && <th>{t("Actual")}</th>}
            <th className="l">{t.c("execution", "Fill")}</th>
          </tr>
        </thead>
        <tbody>
          {names.map(name => {
            const target = row.targets[name] ?? 0;
            const held = hasActual ? (row.actual[name] ?? 0) : null;
            const sideVal = target || held || 0;
            const miss = row.unfilled.find(item => item.name === name);
            const status = rebalanceRowStatus(target, held, hasActual, miss, row.skipped);
            return <tr key={name}>
              <td className="l">{name}</td>
              <td className="l fx-t2">{sideVal < 0 ? t.c("position side", "Short") : sideVal > 0 ? t.c("position side", "Long") : t("Not held")}</td>
              {hasRank && <><td>{row.ranks?.[name] ?? ""}</td><td className={toneClass(row.values?.[name] ?? null)}>{row.values?.[name] == null ? "" : signed(row.values[name])}</td></>}
              <td className={toneClass(target)}>{signedWeight(target)}</td>
              {hasActual && <td className={toneClass(held ?? 0)}>{signedWeight(held ?? 0)}</td>}
              <td className="l fx-t2">{status}</td>
            </tr>;
          })}
        </tbody>
      </table>
    </div>}
  </div>;
}

export function HoldingsTable({work, onPickSymbol}: {work: StrategyWork; onPickSymbol?(instrumentId: string): void}) {
  const rows = work.multi?.holdings ?? [];
  return <div className="fx-rtable">
    <table className="fx-g" aria-label={t("Holdings")}>
      <thead>
        <tr>
          <th className="l">{t("Name")}</th>
          <th>{t("Weight")}</th>
          <th>{t("P&L {currency}", { currency: work.currency })}</th>
          <th>{t("Days")}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(row => (
          <tr key={row.name} className={onPickSymbol ? "qx-click" : undefined} onClick={() => onPickSymbol?.(row.instrumentId ?? row.name)}>
            <td className="l">{row.name}</td>
            <td>{pct(row.weight, 1)}</td>
            <td className={toneClass(row.pnl)}>{row.pnl === null ? "" : nf(row.pnl, 2)}</td>
            <td>{row.days === null ? "" : nf(row.days, 0)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  </div>;
}

export function Contributions({rows, currency, onPickSymbol}: {rows: ContributionRow[]; currency: string; onPickSymbol?(instrumentId: string): void}) {
  return <div className="fx-rtable">
    <table className="fx-g" aria-label={t("Contributions")}>
      <thead>
        <tr>
          <th className="l">{t("Name")}</th>
          <th>{t("Net {currency}", { currency })}</th>
          <th>{t("Costs")}</th>
          <th>{t("Trades")}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(row => (
          <tr key={row.name} className={onPickSymbol ? "qx-click" : undefined} onClick={() => onPickSymbol?.(row.instrumentId ?? row.nativeInstrument)}>
            <td className="l">{row.name}</td>
            <td className={toneClass(row.pnl)}>{row.pnl === null ? "" : nf(row.pnl, 2)}</td>
            <td>{nf(row.costs ?? row.fees ?? 0, 2)}</td>
            <td>{row.trades}</td>
          </tr>
        ))}
      </tbody>
    </table>
  </div>;
}

export const Holdings = {Rebalances: RebalanceTable, Positions: HoldingsTable, Contributions};
