/* Parameter Sweep view: key numbers + estimated Frobenius DSR, interactive TxHeatmap, sortable cells table,
   neutral neighbours/edges hints, and lazy cell expansion preview. */
import { t } from "../../i18n";
import { useMemo, useState } from "react";
import { TxButton, TxIcon, TxKeyNumbers, TxSegmented, TxSelect } from "@talyx/sdk";
import { TxHeatmap, type TxHeatCell } from "../../ui";
import { Fig } from "./Fig";
import { METRIC_LABEL, axisLabel, caseTitle, cls, deltaMetricText, metricText, nf, same, span, stateText, valueText } from "./format";
import type { AxisValue, Metric, SweepAxis, SweepCase, SweepDetail } from "./types";
import type { VerifyOnTicksResult } from "../api";

export interface SweepViewProps {
  detail: SweepDetail;
  pending?: boolean;
  expanding?: number | null;
  verifying?: number | null;
  tickVerification?: VerifyOnTicksResult | null;
  canVerifyTicks?: boolean;
  verifyTicksDisabledReason?: string | null;
  onCell(index: number): void;
  onUse?(index: number): void;
  onGenerate(index: number): void;
  onVerifyTicks?(index: number): void;
  onRunCell?(index: number): void;
  onOpenResults?(index: number): void;
  onInspect?(index: number): void;
  onWiden?(axis: SweepAxis, end: "smallest" | "largest"): void;
}

const MEASURES: Metric[] = ["sharpe", "totalReturn", "maxDrawdown", "trades"];

export function heatGrid(detail: SweepDetail, xName: string, yName: string | null, metric: Metric) {
  const {axes, cases} = detail;
  const indexToShow = detail.selected ?? detail.viewed ?? detail.bestIndex;
  const looked = indexToShow == null ? cases.find(item => item.state === "completed")
    : cases.find(item => item.index === indexToShow);
  const xs = axes.find(axis => axis.name === xName);
  const ys = yName ? axes.find(axis => axis.name === yName) ?? null : null;
  if (!xs || !looked) return {x: [] as string[], y: [""], cells: [[]] as (TxHeatCell | null)[][], index: [[]] as (number | null)[][], selected: undefined, best: undefined, held: {} as Record<string, AxisValue>};

  const held: Record<string, AxisValue> = {};
  for (const axis of axes) if (axis.name !== xName && axis.name !== yName) held[axis.name] = looked.params[axis.name];
  const rows = ys ? ys.values : [null];
  const index: (number | null)[][] = [];
  const cells: (TxHeatCell | null)[][] = [];
  let selected: [number, number] | undefined;
  let best: [number, number] | undefined;

  rows.forEach((row, r) => {
    index.push([]);
    cells.push([]);
    xs.values.forEach((column, c) => {
      const wanted = {...held, [xName]: column, ...(ys && yName ? {[yName]: row as AxisValue} : {})};
      const item = cases.find(found => axes.every(axis => same(found.params[axis.name], wanted[axis.name] as AxisValue)));
      index[r].push(item ? item.index : null);
      const value = item?.state === "completed" ? item.metrics?.[metric] : undefined;
      cells[r].push(
        !item ? null
          : item.state === "failed" ? {state: "failed", title: caseTitle(axes, item.params) + " · " + stateText(item)}
            : value == null ? {state: "notrun", title: caseTitle(axes, item.params)}
              : {value, title: caseTitle(axes, item.params)},
      );
      if (item && item.index === (detail.selected ?? detail.viewed)) selected = [r, c];
      if (item && item.index === detail.bestIndex) best = [r, c];
    });
  });
  return {x: xs.values.map(valueText), y: ys ? ys.values.map(valueText) : [""], cells, index, selected, best, held};
}

export function edgeNote(detail: SweepDetail): string | null {
  const best = detail.cases.find(item => item.index === detail.bestIndex);
  const edge = detail.bestEdges?.[0] ?? best?.edge?.[0];
  if (!edge) return null;
  return t("{setting} {value} is the {end} value tried ({low}–{high}); the best may lie beyond", {
    setting: edge.label ?? edge.name,
    value: valueText(edge.value),
    end: edge.end === "largest" ? t("largest") : t("smallest"),
    low: valueText(edge.low),
    high: valueText(edge.high),
  });
}

const VERIFY_METRICS: Metric[] = ["totalReturn", "cagr", "sharpe", "maxDrawdown", "winRate", "trades"];

export function VerifyTicksComparison({result}: {result: VerifyOnTicksResult}) {
  const kindLabel = result.tickKind === "trades" ? t("Trade ticks") : t("Quote ticks");
  const rangeText = result.verifiedRange?.start || result.verifiedRange?.end
    ? `${result.verifiedRange?.start ?? "—"} – ${result.verifiedRange?.end ?? "—"}`
    : null;
  return (
    <div className="sv-verify">
      <div className="sv-tablehead">
        <b>{t("Real tick verification")}</b>
        <span className="dim">
          {kindLabel} · {t("{count} ticks", { count: nf(result.ticksProcessed, 0) })}
          {rangeText ? ` · ${rangeText}` : ""}
          {result.engineBuildId ? ` · ${result.engineBuildId}` : ""}
        </span>
      </div>
      <table className="sv-table" aria-label={t("Real tick verification")}>
        <thead>
          <tr>
            <th className="l">{t("Measure")}</th>
            <th>{t("Bars")}</th>
            <th>{t("Real ticks")}</th>
            <th>{t("Difference")}</th>
          </tr>
        </thead>
        <tbody>
          {VERIFY_METRICS.map(m => {
            const base = result.baselineMetrics[m] ?? null;
            const verified = result.verifiedMetrics[m] ?? null;
            const delta = result.deltas[m] ?? (base != null && verified != null ? verified - base : null);
            return (
              <tr key={m}>
                <td className="l">{METRIC_LABEL[m]}</td>
                <td className="dim">{metricText(m, base) || "—"}</td>
                <td>{metricText(m, verified) || "—"}</td>
                <td className={cls(delta)}>{delta == null ? "—" : deltaMetricText(m, delta)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {Array.isArray(result.warnings) && result.warnings.length > 0 && (
        <p className="sv-dsr-note" role="status">
          {result.warnings.map(w => (typeof w === "string" ? w : w?.message ?? "")).filter(Boolean).join(" · ")}
        </p>
      )}
    </div>
  );
}

export function SweepView({
  detail, pending, expanding, verifying, tickVerification, canVerifyTicks = true, verifyTicksDisabledReason,
  onCell, onUse, onGenerate, onVerifyTicks, onRunCell, onOpenResults, onInspect, onWiden,
}: SweepViewProps) {
  const {axes, cases} = detail;
  const [pick, setPick] = useState<{x?: string; y?: string; metric?: Metric}>({});
  const metric: Metric = pick.metric ?? (MEASURES.includes(detail.metric) ? detail.metric : "sharpe");
  const xName = axes.length === 0 ? "" : pick.x && axes.some(axis => axis.name === pick.x) ? pick.x : axes[0].name;
  const yName = axes.length < 2 ? null : pick.y && pick.y !== xName && axes.some(axis => axis.name === pick.y) ? pick.y : axes.find(axis => axis.name !== xName)!.name;
  const grid = useMemo(() => (xName ? heatGrid(detail, xName, yName, metric) : heatGrid(detail, "", null, metric)), [detail, xName, yName, metric]);

  const completed = cases.filter(item => item.state === "completed");
  const best = cases.find(item => item.index === detail.bestIndex) ?? null;
  const worst = completed.filter(item => item.metrics?.sharpe != null)
    .reduce<SweepCase | null>((low, item) => (low === null || item.metrics!.sharpe! < low.metrics!.sharpe! ? item : low), null);
  const viewed = cases.find(item => item.index === (detail.selected ?? detail.viewed));
  const dsr = detail.dsr;

  const numbers = useMemo(() => [
    {label: t("Combinations"), value: String(detail.total), delta: axes.map(axis => axis.values.length).join(" × ")},
    {label: t("Best {metric}", { metric: METRIC_LABEL[detail.metric] }), value: best ? metricText(detail.metric, best.metrics?.[detail.metric]) : "—", delta: best ? axes.map(axis => valueText(best.params[axis.name])).join(", ") : undefined},
    {label: t("Best neighbourhood"), value: best?.neighbours != null ? nf(best.neighbours, 2) : "—", delta: best && best.neighbourCount ? (best.neighbourCount === 1 ? t("{count} neighbour", { count: best.neighbourCount }) : t("{count} neighbours", { count: best.neighbourCount })) : undefined},
    {label: t("Deflated Sharpe"), value: dsr?.dsr != null ? `${(dsr.dsr * 100).toFixed(0)}%` : "—", delta: dsr?.nEffective != null ? t("Estimated trials {n}", { n: nf(dsr.nEffective, 1) }) : undefined},
    {label: t("Worst {sharpe}", { sharpe: METRIC_LABEL.sharpe }), value: worst ? nf(worst.metrics?.sharpe, 2) : "—"},
  ], [detail, best, worst, dsr, axes]);

  const ordered = useMemo(() => [...cases].sort((a, b) => (b.metrics?.[metric] ?? -Infinity) - (a.metrics?.[metric] ?? -Infinity)), [cases, metric]);

  if (!axes.length) return <p className="sv-why" role="status">{t("This sweep has no axes yet")}</p>;
  if (detail.failed === detail.total && detail.total > 0) {
    return <p className="sv-why" role="status">{t("All {total} combinations failed; the first one: {cases}", { total: detail.total, cases: cases[0] ? stateText(cases[0]).replace(/^Failed: /, "") : "" })}</p>;
  }

  const heat = {x: xName, y: yName, held: Object.fromEntries(Object.entries(grid.held).map(([name, value]) => [name, valueText(value)]))};
  const note = edgeNote(detail);
  const firstEdge = detail.bestEdges?.[0] ?? best?.edge?.[0];
  const showState = cases.some(item => item.state !== "completed");

  return <div className="sv-sweep">
    <TxKeyNumbers items={numbers} />
    {dsr && (dsr.highDimNotice || dsr.dsr == null) && <p className="sv-dsr-note" role="status">
      {dsr.dsr == null ? t("insufficient data") : t("Many trials relative to daily observations. The estimate may be unstable.")}
    </p>}
    <div className="sv-split">
      <div className="sv-heatbox">
        {axes.length > 2 && <div className="sv-axes">
          <label>x <TxSelect aria-label={t("X axis")} value={heat.x} onChange={event => setPick({x: event.target.value, y: heat.y === event.target.value ? undefined : heat.y ?? undefined, metric})}>{axes.map(axis => <option key={axis.name} value={axis.name}>{axisLabel(axis)}</option>)}</TxSelect></label>
          <label>y <TxSelect aria-label={t("Y axis")} value={heat.y ?? ""} onChange={event => setPick({x: heat.x, y: event.target.value, metric})}>{axes.filter(axis => axis.name !== heat.x).map(axis => <option key={axis.name} value={axis.name}>{axisLabel(axis)}</option>)}</TxSelect></label>
          <span className="sv-held">{t("Others held at: {settings}", { settings: Object.entries(heat.held).map(([name, value]) => `${axisLabel(axes.find(axis => axis.name === name)!)} ${value}`).join(", ") })}</span>
        </div>}
        <TxHeatmap
          title={yName ? `${axisLabel(axes.find(axis => axis.name === xName)!)} × ${axisLabel(axes.find(axis => axis.name === yName)!)}` : axisLabel(axes[0])}
          metric={<TxSegmented label={t("Measure")} value={metric} onChange={next => setPick({...pick, metric: next})} options={MEASURES.map(value => ({value, label: METRIC_LABEL[value]}))} />}
          x={grid.x} y={grid.y} cells={grid.cells} selected={grid.selected} best={grid.best} scale="neutral"
          format={value => metricText(metric, value)}
          onCell={(row, column) => {
            const found = grid.index[row]?.[column];
            if (found !== null && found !== undefined) onCell(found);
          }}
        />
        {note && <p className="sv-edge">{note}{onWiden && firstEdge && <>{" "}<TxButton size="sm" variant="quiet" onClick={() => onWiden(axes.find(axis => axis.name === firstEdge.name)!, firstEdge.end)}>{t("Widen the range")}</TxButton></>}</p>}
      </div>
      <div className="sv-tablebox">
        <div className="sv-tablehead"><b>{t("Combinations")}</b> <span className="dim">{cases.length}</span></div>
        <table className="sv-table">
          <thead>
            <tr>
              {axes.map(axis => <th key={axis.name} className="l">{axisLabel(axis)}</th>)}
              <th>{t.c("performance", "Return")}</th>
              <th>{METRIC_LABEL.sharpe}</th>
              <th>{t("Max DD")}</th>
              <th>{t("Trades")}</th>
              {showState && <th className="l">{t("State")}</th>}
            </tr>
          </thead>
          <tbody>
            {ordered.map(item => (
              <tr key={item.index} data-click="" data-on={item.index === viewed?.index ? "" : undefined} onClick={() => onCell(item.index)}>
                {axes.map(axis => <td key={axis.name} className="l">{valueText(item.params[axis.name])}</td>)}
                <td className={cls(item.metrics?.totalReturn)}>{metricText("totalReturn", item.metrics?.totalReturn)}</td>
                <td>{metricText("sharpe", item.metrics?.sharpe)}</td>
                <td>{metricText("maxDrawdown", item.metrics?.maxDrawdown)}</td>
                <td className="dim">{item.trades ?? item.metrics?.trades ?? "—"}</td>
                {showState && <td className="l dim">{stateText(item)}</td>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
    {!viewed && <p className="sv-why">{t("Select a combination in the grid or table.")}</p>}
    {viewed && viewed.state !== "completed" && <p className="sv-why">{caseTitle(axes, viewed.params)} · {stateText(viewed)}</p>}
    {viewed?.state === "completed" && <>
      <div className="sv-sub">
        <b>{caseTitle(axes, viewed.params)}</b>
        <span className="dim">
          {t("Sharpe {sharpe}, max DD {value}", { sharpe: nf(viewed.metrics?.sharpe, 2), value: metricText("maxDrawdown", viewed.metrics?.maxDrawdown) })}
        </span>
        {expanding === viewed.index && <span className="dim">{t("Expanding cell report…")}</span>}
        {verifying === viewed.index && <span className="dim">{t("Verifying on real ticks…")}</span>}
        <span className="sv-grow" />
        {onInspect && viewed.reportBuilt && <TxButton size="sm" variant="quiet" onClick={() => onInspect(viewed.index)}>{t("Trades & chart")}</TxButton>}
        {onOpenResults && viewed.reportBuilt && <TxButton size="sm" variant="quiet" onClick={() => onOpenResults(viewed.index)}>{t("Cell results")}</TxButton>}
        {!pending && !viewed.reportBuilt && expanding == null && <TxButton size="sm" onClick={() => onGenerate(viewed.index)}>
          {t("Build report · rerun original code")}
        </TxButton>}
        {onVerifyTicks && (
          <TxButton
            size="sm"
            variant="quiet"
            loading={verifying === viewed.index}
            disabled={!canVerifyTicks || verifying != null}
            title={!canVerifyTicks ? (verifyTicksDisabledReason ?? undefined) : t("Re-run this combination on real ticks without overwriting the bar report")}
            onClick={() => onVerifyTicks(viewed.index)}
          >
            {t("Verify on real ticks")}
          </TxButton>
        )}
        {onUse && <TxButton size="sm" onClick={() => onUse(viewed.index)}>{t("Apply parameters")}</TxButton>}
        {onRunCell && <TxButton variant="quiet" size="sm" onClick={() => onRunCell(viewed.index)}><TxIcon name="play" />{t("Apply parameters and run")}</TxButton>}
      </div>
      {tickVerification && tickVerification.cell === viewed.index && <VerifyTicksComparison result={tickVerification} />}
      {detail.figures.preview && <Fig fig={detail.figures.preview} label={t("Equity of the combination")} />}
    </>}
  </div>;
}

export const sweepSeconds = (detail: SweepDetail) => detail.estimate ? span(detail.estimate.seconds) : "";
