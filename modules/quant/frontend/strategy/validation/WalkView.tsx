/* Walk-Forward view: Anchored/Rolling OOS stitched equity + neutral efficiency & handoff close costs + windows table. */
import { t } from "../../i18n";
import { TxButton, TxKeyNumbers } from "@talyx/sdk";
import { TxRegionHead } from "../../ui";
import type { VerifyOnTicksResult } from "../api";
import { Fig } from "./Fig";
import { METRIC_LABEL, axisLabel, cls, monthYear, nf, sgnPc, valueText } from "./format";
import { VerifyTicksComparison } from "./SweepView";
import type { SweepDetail, Walk, WalkWindow } from "./types";

export const pickedText = (window: WalkWindow) => window.kept ? t("none traded") : nf(window.sharpePicked, 2);
export const valuesText = (window: WalkWindow, axes: SweepDetail["axes"]) =>
  window.kept ? t("#{number}'s values", { number: window.kept }) : axes.map(axis => valueText(window.values[axis.name])).join(" · ");
export const tradedSharpe = (window: WalkWindow) => window.sharpeTraded;

export function walkNumbers(walk: Walk) {
  const picks = walk.windows.filter(item => item.sharpePicked != null);
  const mean = (values: number[]) => values.length ? values.reduce((a, b) => a + b, 0) / values.length : null;
  const stitched = walk.stitched;
  const total = walk.stitchedStats?.totalReturn ?? null;
  const maxDrawdown = walk.stitchedStats?.maxDrawdown ?? null;
  return {
    total,
    sharpeOut: walk.stitchedStats?.sharpe ?? null,
    sharpeIn: mean(picks.map(item => item.sharpePicked as number)),
    from: stitched[0]?.[0],
    to: stitched[stitched.length - 1]?.[0],
    maxDrawdown,
  };
}

export function walkUnitShort(unit?: Walk["unit"]): string {
  if (unit === "hour") return t.c("unit", "h");
  if (unit === "day") return t.c("unit", "d");
  if (unit === "week") return t.c("unit", "wk");
  return t.c("unit", "mo");
}

export interface WalkViewProps {
  detail: SweepDetail;
  verifying?: boolean;
  tickVerification?: VerifyOnTicksResult | null;
  canVerifyTicks?: boolean;
  verifyTicksDisabledReason?: string | null;
  onVerifyTicks?(): void;
}

export function WalkView({
  detail,
  verifying = false,
  tickVerification = null,
  canVerifyTicks = true,
  verifyTicksDisabledReason,
  onVerifyTicks,
}: WalkViewProps) {
  const walk = detail.walk;
  if (!walk || walk.windows.length === 0) {
    return <p className="sv-why" role="status">{t("This walk-forward has no windows yet")}</p>;
  }
  const n = walkNumbers(walk);
  const eff = walk.efficiency;
  const modeLabel = walk.windowType === "anchored" ? t("Anchored") : t("Rolling");
  const unitShort = walkUnitShort(walk.unit);
  const continuousCarry = walk.handoff === "continuous_carry";
  const windowDelta = continuousCarry
    ? t("positions carried continuously")
    : walk.totalHandoffCloseCost
      ? t("handoff cost {cost}", { cost: nf(walk.totalHandoffCloseCost, 2) })
      : undefined;
  const items = [
    {label: t("Return, out of sample"), value: sgnPc(n.total, 1), tone: n.total == null ? undefined : n.total < 0 ? "down" as const : "up" as const, delta: n.from && n.to ? `${monthYear(n.from)} – ${monthYear(n.to)}` : undefined},
    {label: t("Sharpe, out of sample"), value: nf(n.sharpeOut, 2)},
    {label: t("Sharpe, picked on"), value: nf(n.sharpeIn, 2), delta: t("mean of the windows")},
    {label: t("Efficiency"), value: eff == null ? "—" : nf(eff, 2), delta: modeLabel},
    {label: t("Windows"), value: String(walk.windows.length), delta: windowDelta},
    {label: t("Max drawdown"), value: sgnPc(n.maxDrawdown, 1), delta: t("out of sample")},
  ];
  return <div className="sv-walk">
    <TxKeyNumbers items={items} />
    <TxRegionHead
      title={continuousCarry ? t("Out of sample, continuous carry") : t("Out of sample, stitched")}
      sub={t("{mode} · train {pickOn}{unit} / test {trade}{unit}", {
        mode: modeLabel,
        pickOn: walk.trainLength ?? walk.pickOn,
        trade: walk.testLength ?? walk.trade,
        unit: unitShort,
      })}
    >
      {onVerifyTicks && (
        <TxButton
          size="sm"
          variant="quiet"
          loading={verifying}
          disabled={!canVerifyTicks || verifying}
          title={!canVerifyTicks ? (verifyTicksDisabledReason ?? undefined) : t("Re-run out-of-sample walk-forward on real ticks without overwriting the bar report")}
          onClick={onVerifyTicks}
        >
          {t("Verify on real ticks")}
        </TxButton>
      )}
    </TxRegionHead>
    {verifying && <p className="sv-dsr-note" role="status">{t("Verifying on real ticks…")}</p>}
    {tickVerification && <VerifyTicksComparison result={tickVerification} />}
    <Fig fig={detail.figures.walk} label={t("Walk-forward equity")} />
    <TxRegionHead title={t("Windows")} sub={String(walk.windows.length)} />
    <div className="sv-tablebox">
      <table className="sv-table">
        <thead>
          <tr>
            <th>{t("Window")}</th>
            <th className="l">{t("Picked on")}</th>
            <th className="l">{t("Traded")}</th>
            {detail.axes.map(axis => <th key={axis.name}>{axisLabel(axis)}</th>)}
            <th>{t("{sharpe}, picked on", { sharpe: METRIC_LABEL.sharpe })}</th>
            <th>{t("{sharpe}, traded", { sharpe: METRIC_LABEL.sharpe })}</th>
            <th>{t("Return, traded")}</th>
            <th>{t("Trades")}</th>
          </tr>
        </thead>
        <tbody>
          {walk.windows.map(window => (
            <tr key={window.n}>
              <td>{window.n}{!!window.trainFailedCount && <span className="sv-failed" title={window.trainErrors?.join("\n")}>
                {" · "}{t("{n} failed", {n: window.trainFailedCount})}</span>}</td>
              <td className="l dim">{window.trainFrom && window.trainTo ? `${window.trainFrom} – ${window.trainTo}` : `${monthYear(window.pickedOn[0])} – ${monthYear(window.pickedOn[1])}`}</td>
              <td className="l">{window.testFrom && window.testTo ? `${window.testFrom} – ${window.testTo}` : `${monthYear(window.traded[0])} – ${monthYear(window.traded[1])}`}</td>
              {window.kept
                ? <td colSpan={detail.axes.length} className="dim">{valuesText(window, detail.axes)}</td>
                : detail.axes.map(axis => <td key={axis.name}>{valueText(window.values[axis.name])}</td>)}
              <td className="dim">{pickedText(window)}</td>
              {window.failed
                ? <td colSpan={3} className="l sv-failed">{t("Failed: {failed}", { failed: window.failed })}</td>
                : <>
                    <td className={cls(tradedSharpe(window))}>{nf(tradedSharpe(window), 2)}</td>
                    <td className={cls(window.returnTraded)}>{sgnPc(window.returnTraded, 1)}</td>
                    <td className="dim">{window.trades ?? ""}</td>
                  </>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  </div>;
}
