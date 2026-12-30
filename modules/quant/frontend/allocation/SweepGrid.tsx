/* Lightweight 2D Parameter Sweep for Allocation:
   - DELETED @costMultiple / cost_multiple completely (use post-hoc cost_sensitivity instead!).
   - Preserves weightsMove neighbor drift & interactive 2D heatmap + table integrated into Runs. */
import { isFieldVisible, type AllocationPoolEligibility } from "./settingsRules";
import { readAxis } from "./axis";
import { t } from "../i18n";
import { useMemo, useState } from "react";
import { TxButton, TxDialog, TxInput, TxSegmented, TxSelect } from "@talyx/sdk";
import { TxHeatmap, TxRegionHead, type TxHeatCell } from "../ui";
import { nf, pc, pct } from "../shared/format";
import type { SweepCellRow, SweepSectionData } from "./api";

const LABELS: Record<string, string> = {
  lookback: t("Lookback"),
  covariance: t("Covariance"),
  objective: t("Objective"),
  risk_measure: t("Risk measure"),
  max_weight: t("Max weight"),
  min_weight: t("Min weight"),
  max_turnover: t("Turnover cap"),
  frequency: t("Frequency"),
  ew_half_life: t("EW half-life"),
  risk_aversion: t("Risk aversion"),
  borrow_pct: t("Short borrow rate (%/yr)"),
  margin_interest_pct: t("Margin interest (%/yr)"),
};

const UNITS: Record<string, string> = {
  lookback: "d",
  max_weight: "%",
  min_weight: "%",
  max_turnover: "%",
  ew_half_life: "d",
  borrow_pct: t("%/yr"),
  margin_interest_pct: t("%/yr"),
};

export const DEFAULT_SWEEP_AXIS_NAMES = [
  "lookback",
  "covariance",
  "risk_measure",
  "objective",
  "max_weight",
  "min_weight",
  "max_turnover",
  "frequency",
  "borrow_pct",
  "margin_interest_pct",
] as const;

export const axisLabel = (name: string) =>
  name.startsWith("group_max:") ? t("{group} max", { group: name.slice("group_max:".length) }) : (LABELS[name] ?? name);

const axisValue = (row: SweepCellRow, axis: string) => row["param." + axis] ?? row[axis];

const withUnit = (name: string, value: unknown) =>
  `${value}${name.startsWith("group_max:") ? "%" : (UNITS[name] ?? "")}`;

export const allocationCellLabel = (sweep: SweepSectionData, row: SweepCellRow) =>
  sweep.axes.map(axis => axisLabel(axis) + " " + withUnit(axis, axisValue(row, axis))).join(" · ");

type MeasureKey = "sharpe" | "cagr" | "turnover" | "weightsMove";

const MEASURES: Record<MeasureKey, { label: string; pick(row: SweepCellRow): number | undefined; format(v: number): string }> = {
  sharpe: { label: t("Sharpe"), pick: r => (typeof r.sharpe === "number" ? r.sharpe : undefined), format: v => nf(v, 2) },
  cagr: { label: "CAGR", pick: r => (typeof r.cagr === "number" ? r.cagr : undefined), format: v => pc(v, 1) },
  turnover: { label: t("Turnover"), pick: r => (typeof r.turnover === "number" ? r.turnover : undefined), format: v => pct(v, 0) },
  weightsMove: { label: t("Weights move"), pick: r => (typeof r.weightsMove === "number" ? r.weightsMove : undefined), format: v => nf(v, 1) },
};

export function SweepGrid({
  sweep,
  selectedCell,
  onSelectCell,
  onApplyCell,
  onReport,
}: {
  sweep: SweepSectionData;
  selectedCell: number | null;
  onSelectCell(cell: number): void;
  onApplyCell(cell: number): void;
  onReport(cell: number): void;
}) {
  const [measure, setMeasure] = useState<MeasureKey>("sharpe");
  const cells = sweep.cells ?? [];
  const [ax, ay] = sweep.axes ?? [];

  const rowValues = useMemo(() => {
    if (!ax) return [];
    return Array.from(new Set(cells.map(c => String(axisValue(c, ax))))).sort((a, b) => Number(a) - Number(b) || a.localeCompare(b)).reverse();
  }, [cells, ax]);

  const colValues = useMemo(() => {
    if (!ay) return [""];
    return Array.from(new Set(cells.map(c => String(axisValue(c, ay))))).sort((a, b) => Number(a) - Number(b) || a.localeCompare(b));
  }, [cells, ay]);

  if (!ax || !cells.length) return null;

  const spec = MEASURES[measure];
  const cellAt = (r: number, c: number) =>
    cells.find(item => String(axisValue(item, ax)) === rowValues[r] && (!ay || String(axisValue(item, ay)) === colValues[c]));

  const grid: TxHeatCell[][] = rowValues.map((_, r) =>
    colValues.map((__, c) => {
      const item = cellAt(r, c);
      if (!item) return { state: "notrun" };
      if (item.state === "failed") return { state: "failed", title: item.error };
      const val = spec.pick(item);
      return val === undefined ? { state: "notrun" } : { value: val, title: `${spec.label} ${spec.format(val)}` };
    }),
  );

  const chosen = cells.find(c => c.cell === selectedCell && c.state === "completed");
  const mark: [number, number] | undefined = chosen
    ? [Math.max(0, rowValues.indexOf(String(axisValue(chosen, ax)))), ay ? Math.max(0, colValues.indexOf(String(axisValue(chosen, ay)))) : 0]
    : undefined;
  const doneCount = cells.filter(c => c.state === "completed").length;

  return (
    <section className="al-card al-sweep">
      <TxRegionHead
        title={t("2D Parameter Sweep")}
        sub={t("{axes} · {done}/{total} completed", {
          axes: [ax, ay].filter(Boolean).map(axisLabel).join(" × "),
          done: doneCount,
          total: cells.length,
        })}
      >
        <TxSegmented
          size="sm"
          label={t("Measure")}
          value={measure}
          onChange={v => setMeasure(v as MeasureKey)}
          options={(Object.keys(MEASURES) as MeasureKey[]).map(k => ({ value: k, label: MEASURES[k].label }))}
        />
      </TxRegionHead>

      <div className="al-swg al-card-pad">
        <div className="al-hm">
          <span className="al-axisy">{axisLabel(ax)}</span>
          <TxHeatmap
            title=""
            x={ay ? colValues.map(v => withUnit(ay, v)) : [spec.label]}
            y={rowValues.map(v => withUnit(ax, v))}
            format={spec.format}
            cells={grid}
            selected={mark}
            onCell={(r, c) => {
              const item = cellAt(r, c);
              if (item) onSelectCell(item.cell);
            }}
          />
          {ay && <span className="al-axisx">{axisLabel(ay)}</span>}
        </div>

        <div className="fx-rtable">
          <table className="fx-g">
            <thead>
              <tr>
                {[ax, ay].filter(Boolean).map(name => <th key={name} className="l">{axisLabel(name)}</th>)}
                <th>CAGR</th>
                <th>{t("Sharpe")}</th>
                <th>{t("Volatility")}</th>
                <th>{t("Max DD")}</th>
                <th>{t("Turnover")}</th>
                <th title={t("Average one-way weight drift against neighbouring cells (pt)")}>{t("Weights move")}</th>
              </tr>
            </thead>
            <tbody>
              {cells.map(item => (
                <tr
                  key={item.cell}
                  data-selected={selectedCell === item.cell ? "" : undefined}
                  className="al-clickable"
                  onClick={() => onSelectCell(item.cell)}
                >
                  {[ax, ay].filter(Boolean).map(name => <td key={name} className="l">{withUnit(name, axisValue(item, name))}</td>)}
                  {item.state === "completed" ? (
                    <>
                      <td>{item.cagr != null ? pc(item.cagr, 2) : "—"}</td>
                      <td>{item.sharpe != null ? nf(item.sharpe, 2) : "—"}</td>
                      <td>{item.vol != null ? pct(item.vol, 2) : "—"}</td>
                      <td>{item.maxDrawdown != null ? pc(item.maxDrawdown, 1) : "—"}</td>
                      <td>{item.turnover != null ? pct(item.turnover, 0) : "—"}</td>
                      <td>{item.weightsMove != null ? nf(item.weightsMove, 1) : "—"}</td>
                    </>
                  ) : (
                    <td colSpan={6} className="fx-attn">{item.error || t("failed")}</td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {chosen && (
        <div className="al-cellbar">
          <b>{allocationCellLabel(sweep, chosen)}</b>
          <span className="tx-spacer" />
          <TxButton size="sm" onClick={() => onReport(chosen.cell)}>{t("Cell results")}</TxButton>
          <TxButton size="sm" variant="primary" onClick={() => onApplyCell(chosen.cell)}>
            {t("Apply cell settings")}
          </TxButton>
        </div>
      )}
    </section>
  );
}

/** Allowed sweep axis names (strictly excludes removed @costMultiple / cost_multiple). */
export function buildSweepAxisOptions(
  groupNames: string[],
  values: Record<string, unknown> = {},
  poolEligibility?: AllocationPoolEligibility,
): string[] {
  return [
    ...DEFAULT_SWEEP_AXIS_NAMES.filter(field => isFieldVisible(field, values, undefined, poolEligibility)),
    ...(isFieldVisible("group_limits", values, undefined, poolEligibility) ? groupNames.map(g => `group_max:${g}`) : []),
  ];
}

export function SweepDialog({
  open,
  names,
  onCancel,
  onStart,
}: {
  open: boolean;
  names: string[];
  onCancel(): void;
  onStart(axes: { name: string; values: (string | number)[] }[]): void;
}) {
  const cleanNames = names.filter(n => n !== "@costMultiple" && n !== "cost_multiple" && n !== "costMultiple");
  const [first, setFirst] = useState({ name: cleanNames[0] ?? "lookback", text: "126, 252, 504" });
  const [second, setSecond] = useState({ name: cleanNames[4] ?? cleanNames[1], text: "" });

  const one = readAxis(first.name, first.text);
  const two = readAxis(second.name, second.text);
  const axes = [{name:first.name, values:one.values}];
  if (two.values.length) axes.push({name:second.name, values:two.values});
  const total = axes.reduce((acc, axis) => acc * axis.values.length, 1);
  const error = one.error ?? two.error ?? (two.values.length && first.name === second.name
    ? t("Choose distinct parameters supported by this allocation method.")
    : total > 1000 ? t("Sweep exceeds maximum 1,000 grid combinations.") : null);
  const ready = one.values.length > 0 && !error;

  return (
    <TxDialog
      open={open}
      title={t("Run 2D parameter sweep")}
      onOpenChange={next => { if (!next) onCancel(); }}
      footer={
        <>
          <TxButton size="sm" onClick={onCancel}>{t("Cancel")}</TxButton>
          <TxButton
            variant="primary"
            size="sm"
            disabled={!ready}
            onClick={() => onStart(axes)}
          >
            {t("Run {count} combinations", { count: ready ? total : 0 })}
          </TxButton>
        </>
      }
    >
      <div className="al-sweepform">
        <div className="al-sweeprow">
          <TxSelect
            aria-label={t("Axis 1")}
            value={first.name}
            onChange={event => setFirst({ ...first, name: event.target.value })}
          >
            {cleanNames.map(name => <option key={name} value={name}>{axisLabel(name)}</option>)}
          </TxSelect>
          <TxInput
            aria-label={t("Axis 1 values")}
            value={first.text}
            placeholder={t("e.g. 126, 252, 504")}
            aria-invalid={!!one.error || undefined}
            onChange={event => setFirst({ ...first, text: event.target.value })}
          />
        </div>
        <div className="al-sweeprow">
          <TxSelect
            aria-label={t("Axis 2")}
            value={second.name}
            onChange={event => setSecond({ ...second, name: event.target.value })}
          >
            {cleanNames.map(name => <option key={name} value={name}>{axisLabel(name)}</option>)}
          </TxSelect>
          <TxInput
            aria-label={t("Axis 2 values (optional)")}
            value={second.text}
            placeholder={t("optional, e.g. 20, 30, 40")}
            aria-invalid={!!two.error || undefined}
            onChange={event => setSecond({ ...second, text: event.target.value })}
          />
        </div>
        {error && <span className="fx-attn" role="alert">{error}</span>}
      </div>
    </TxDialog>
  );
}
