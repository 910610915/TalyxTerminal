/* Current period target weights & rebalance trades table for Allocation Work.
   ZERO ReviewBox, ZERO Pin/Trial click-to-hold, ZERO proxy badges.
   Displays neutral plain-text long-holiday deferral date notice (build.md 六.4) when present. */
import { t } from "../i18n";
import { useState } from "react";
import { TxButton, TxSegmented } from "@talyx/sdk";
import { TxRegionHead } from "../ui";
import { dayText, nf, pct, sgn } from "../shared/format";
import { cashRateLabel, groupDisplay } from "./api";
import type { CostRow, PeriodTableRow, ThisPeriodRow } from "./api";

const dpt = (value: number) =>
  Math.abs(value) < 0.00005
    ? <span className="fx-t3">0.00</span>
    : <span className={value > 0 ? "tx-up" : "tx-down"}>{sgn(value * 100, 2)}</span>;

const formatMoney = (value: number, currency: string) => {
  const size = Math.abs(value);
  const sign = value < 0 ? "\u2212" : "";
  const prefix = currency === "USD" ? "$" : `${currency} `;
  if (size >= 1e6) return `${sign}${prefix}${nf(size / 1e6, 2)}M`;
  if (size >= 1e3) return `${sign}${prefix}${nf(size / 1e3, 1)}k`;
  return `${sign}${prefix}${nf(size, 0)}`;
};

export function ThisPeriod({
  rows,
  groups,
  periodDate,
  pickedDate,
  periodMeta,
  capital,
  currency,
  costs,
  cashRateBasis,
  onClearPicked,
}: {
  rows: ThisPeriodRow[];
  groups: string[];
  periodDate: string | null;
  pickedDate: string | null;
  periodMeta: PeriodTableRow | null;
  capital: number | null;
  currency: string;
  costs: CostRow[];
  cashRateBasis?: string | null;
  onClearPicked(): void;
}) {
  const [view, setView] = useState<"weights" | "trades">("weights");
  const costBps = Object.fromEntries(costs.map(c => [c.group, c.bps]));
  const hasDrifted = capital != null && rows.some(r => r.drifted != null);
  const totalWeight = rows.reduce((s, r) => s + r.weight, 0);
  const uninvestedCash = Math.max(0, 1 - totalWeight);
  const hasCash = uninvestedCash > 1e-4;
  const effectiveAssets = (() => {
    const hhi = rows.reduce((s, r) => s + r.weight * r.weight, 0);
    return hhi > 1e-9 ? 1 / hhi : 0;
  })();

  const trades = rows.map(r => {
    const amount = r.drifted == null || capital == null ? null : (r.weight - r.drifted) * capital;
    const bps = costBps[r.group ?? "Other"] ?? 0;
    const cost = amount == null ? 0 : Math.abs(amount) * bps / 1e4;
    return { row: r, amount, cost };
  });
  const buys = trades.reduce((sum, item) => sum + Math.max(item.amount ?? 0, 0), 0);
  const sales = trades.reduce((sum, item) => sum - Math.min(item.amount ?? 0, 0), 0);
  const totalCost = trades.reduce((s, item) => s + item.cost, 0);

  const activeDate = pickedDate ?? periodDate;
  const deferralNotice = periodMeta?.deferralNotice?.trim() || "";

  return (
    <section className="al-card">
      <TxRegionHead
        title={pickedDate ? t("Period weights") : t("Current weights & rebalance")}
        sub={activeDate ? t("Effective {date}", { date: dayText(activeDate) }) : undefined}
      >
        {hasDrifted && (
          <TxSegmented
            size="sm"
            label={t("Period view")}
            value={view}
            onChange={v => setView(v as "weights" | "trades")}
            options={[
              { value: "weights", label: t("Weights") },
              { value: "trades", label: t("Rebalance") },
            ]}
          />
        )}
        {pickedDate && (
          <TxButton size="sm" variant="quiet" onClick={onClearPicked}>
            {t("Back to latest")}
          </TxButton>
        )}
      </TxRegionHead>

      {deferralNotice && (
        <div className="al-inline-notice" role="status">
          <span>{deferralNotice}</span>
        </div>
      )}

      <div className="fx-rtable al-card-pad">
        {view === "trades" && hasDrifted ? (
          <table className="fx-g" aria-label={t("Rebalance trades")}>
            <thead>
              <tr>
                <th className="l">{t("Asset")}</th>
                <th className="l">{t("Group")}</th>
                <th>{t("Drifted")}</th>
                <th>{t("Target")}</th>
                <th>{t("Delta (pt)")}</th>
                <th>{t("Amount")}</th>
                <th>{t("Est. cost")}</th>
              </tr>
            </thead>
            <tbody>
              {trades.map(({ row, amount, cost }) => (
                <tr key={row.asset}>
                  <td className="l fx-num">{row.label ?? row.asset}</td>
                  <td className="l fx-t3">{groupDisplay(row.group ?? "Other")}</td>
                  <td className="fx-t3">{row.drifted == null ? "—" : pct(row.drifted, 2)}</td>
                  <td>{pct(row.weight, 2)}</td>
                  <td>{row.drifted == null ? "—" : dpt(row.weight - row.drifted)}</td>
                  <td className={amount == null ? undefined : amount >= 0 ? "tx-up" : "tx-down"}>
                    {amount == null ? "—" : formatMoney(amount, currency)}
                  </td>
                  <td className="fx-t3">{cost >= 0.5 ? formatMoney(-cost, currency) : "—"}</td>
                </tr>
              ))}
              <tr className="al-subtotal">
                <td className="l">{t("Total")}</td>
                <td />
                <td className="fx-t3">{pct(rows.reduce((s, r) => s + (r.drifted ?? 0), 0), 1)}</td>
                <td>{pct(rows.reduce((s, r) => s + r.weight, 0), 1)}</td>
                <td />
                <td className="fx-t3">{t("Buy {buy} · Sell {sell}", { buy: formatMoney(buys, currency), sell: formatMoney(sales, currency) })}</td>
                <td className="fx-t3">{totalCost >= 0.5 ? formatMoney(-totalCost, currency) : "—"}</td>
              </tr>
            </tbody>
          </table>
        ) : (
          <table className="fx-g" aria-label={t("Target weights")}>
            <thead>
              <tr>
                <th className="l">{t("Asset")}</th>
                <th className="l">{t("Group")}</th>
                <th>{t("Target weight")}</th>
                <th>{t("Risk share")}</th>
                <th className="l">{t("Constraint")}</th>
              </tr>
            </thead>
            <tbody>
              {groups.flatMap(groupName => {
                const members = rows.filter(r => (r.group ?? "Other") === groupName);
                if (!members.length) return [];
                const memberRows = members.map(row => (
                  <tr key={row.asset}>
                    <td className="l fx-num">{row.label ?? row.asset}</td>
                    <td className="l fx-t3">{groupDisplay(groupName)}</td>
                    <td>{pct(row.weight, 2)}</td>
                    <td>{pct(row.riskShare, 1)}</td>
                    <td className="l fx-t3">{row.bound ? row.bound : ""}</td>
                  </tr>
                ));
                if (members.length < 2) return memberRows;
                const grpWeight = members.reduce((s, r) => s + r.weight, 0);
                const grpRisk = members.reduce((s, r) => s + r.riskShare, 0);
                return [
                  ...memberRows,
                  <tr key={`sub-${groupName}`} className="al-subtotal">
                    <td className="l">{groupDisplay(groupName)}</td>
                    <td />
                    <td>{pct(grpWeight, 2)}</td>
                    <td>{pct(grpRisk, 1)}</td>
                    <td />
                  </tr>,
                ];
              })}
              {hasCash && (
                <tr className="al-subtotal">
                  <td className="l">{groupDisplay("Uninvested cash")}</td>
                  <td className="l fx-t3">{cashRateLabel(cashRateBasis)}</td>
                  <td>{pct(uninvestedCash, 2)}</td>
                  <td>0.0%</td>
                  <td />
                </tr>
              )}
            </tbody>
          </table>
        )}

        <div className="al-foot-meta">
          <span>{t("Effective assets")}: <b className="fx-num">{nf(effectiveAssets, 1)}</b></span>
          {periodMeta && (
            <>
              {periodMeta.initial && <span>{t("Initial investment")}</span>}
              {periodMeta.plannedTurnover != null && <span>{t("Planned turnover")}: <b className="fx-num">{pct(periodMeta.plannedTurnover, 1)}</b></span>}
              <span>{t("Turnover")}: <b className="fx-num">{pct(periodMeta.turnover, 1)}</b></span>
              {periodMeta.status && periodMeta.status !== "optimal" && (
                <span className="fx-watch">{periodMeta.note || periodMeta.status}</span>
              )}
            </>
          )}
        </div>
      </div>
    </section>
  );
}
