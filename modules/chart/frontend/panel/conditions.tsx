import { indicatorDisplayName, indicatorLabel } from "../indicatorText";
import { t } from "../i18n";
/* One condition, as alerts and screens write it (TradingView's alert condition row): a source, the operator, what it is
   compared with (another source or a value, or a channel's two bounds), or an amount within some bars. */
import { useEffect, useState } from "react";
import { TxButton, TxIcon, TxInput, TxPopover, TxSelect } from "@talyx/sdk";
import type { ChartEntry } from "../store";
import type { CatalogEntry, Condition, ConditionOp, Operand } from "../wire";

export const OPS: { op: ConditionOp; label: string; right: 0 | 1 | 2; amount?: boolean }[] = [
  { op: "crossing", label: t("Crossing"), right: 1 }, { op: "crossing_up", label: t("Crossing up"), right: 1 }, { op: "crossing_down", label: t("Crossing down"), right: 1 },
  { op: "greater", label: t("Greater than"), right: 1 }, { op: "less", label: t("Less than"), right: 1 },
  { op: "entering_channel", label: t("Entering channel"), right: 2 }, { op: "exiting_channel", label: t("Exiting channel"), right: 2 },
  { op: "inside_channel", label: t("Inside channel"), right: 2 }, { op: "outside_channel", label: t("Outside channel"), right: 2 },
  { op: "moving_up", label: t("Moving up"), right: 0, amount: true }, { op: "moving_down", label: t("Moving down"), right: 0, amount: true },
  { op: "moving_up_percent", label: t("Moving up %"), right: 0, amount: true }, { op: "moving_down_percent", label: t("Moving down %"), right: 0, amount: true },
  // An indicator's own alertcondition() fires by itself: nothing to compare it with.
  { op: "triggered", label: t("Triggered"), right: 0 },
];

/** The sources a condition can pick, keyed for a select. */
export type Sources = Map<string, { label: string; operand: Operand }>;

const operatorHelp: Record<ConditionOp, () => string> = {
  crossing: () => t("The value crosses the reference in either direction. Touching it alone does not trigger."),
  crossing_up: () => t("The previous value was at or below the reference and the new value is above it."),
  crossing_down: () => t("The previous value was at or above the reference and the new value is below it."),
  greater: () => t("The current value is above the reference. It need not cross it first."),
  less: () => t("The current value is below the reference. It need not cross it first."),
  entering_channel: () => t("The value moves from outside or on a boundary to strictly between the two bounds."),
  exiting_channel: () => t("The value moves from strictly inside the bounds to a boundary or beyond."),
  inside_channel: () => t("The current value lies strictly between the two bounds."),
  outside_channel: () => t("The current value is at or below the lower bound, or at or above the upper bound."),
  moving_up: () => t("The value has risen by at least the set amount from N bars ago, in the source's own units."),
  moving_down: () => t("The value has fallen by at least the set amount from N bars ago, in the source's own units."),
  moving_up_percent: () => t("The increase from N bars ago reaches the set percentage. A zero starting value cannot trigger."),
  moving_down_percent: () => t("The decrease from N bars ago reaches the set percentage. A zero starting value cannot trigger."),
  triggered: () => t("The indicator's own alert condition is true."),
};

function OperatorPicker({ choices, value, onChange }: {
  choices: typeof OPS; value: ConditionOp; onChange(value: ConditionOp): void;
}) {
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState(value);
  const selected = choices.find(item => item.op === value)!;
  return <TxPopover label={t("Operator")} open={open} onOpenChange={next => { setPreview(value); setOpen(next); }}
    className="chart-operator-picker"
    trigger={<TxButton className="chart-operator-trigger" size="sm" aria-label={`${t("Operator")} · ${selected.label}`} title={operatorHelp[value]()}>
      {selected.label}<TxIcon name="chevron-down" />
    </TxButton>}>
    <div className="chart-operator-choices" onKeyDown={event => {
      const step = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
      if (!step) return;
      const buttons = Array.from(event.currentTarget.querySelectorAll("button"));
      const index = buttons.indexOf(event.target as HTMLButtonElement);
      event.preventDefault();
      buttons[(index + step + buttons.length) % buttons.length]?.focus();
    }}>
      {choices.map(item => <TxButton variant="quiet" key={item.op} type="button" className="tx-menu-item" aria-pressed={item.op === value}
        aria-description={operatorHelp[item.op]()} onMouseEnter={() => setPreview(item.op)} onFocus={() => setPreview(item.op)}
        onClick={() => { onChange(item.op); setOpen(false); }}>{item.label}{item.op === value && <TxIcon name="check" />}</TxButton>)}
    </div>
    <div className="chart-operator-help">{operatorHelp[preview]()}</div>
  </TxPopover>;
}

/** Format an alert/screen indicator source label cleanly without duplicating identical single-plot names (e.g. "CVD: CVD", "量: 成交量") and with locale-consistent colon punctuation. */
export function formatConditionSourceLabel(
  indicatorName: string,
  fieldLabel: string,
  options: { singlePlot: boolean; sameId: boolean; customName: boolean; fullTitle?: string },
): string {
  const src = indicatorName.trim();
  const field = fieldLabel.trim();
  if (!field || src.toLowerCase() === field.toLowerCase()) return src || field;
  if (options.singlePlot && !options.customName) {
    if (options.sameId || (options.fullTitle && options.fullTitle.trim().toLowerCase() === field.toLowerCase())) {
      return field;
    }
  }
  return t("{source}: {field}", { source: src, field });
}

/** A chart's indicator outputs as sources; with `alertConditions`, their alertcondition() calls too. Indicators that read the
    visible range are left out: alerts and screens run without a chart. */
export function indicatorSources(entry: ChartEntry, catalog: CatalogEntry[] | null, alertConditions: boolean): Sources {
  const sources: Sources = new Map();
  for (const indicator of entry.chart!.document.indicators) {
    const definition = catalog?.find(item => item.source === indicator.definition.source && item.id === indicator.definition.id);
    if (definition?.visibleRange || definition?.readsSignals) continue;
    const customName = Boolean(indicator.name);
    const name = indicatorDisplayName(indicator, definition);
    const fullTitle = definition ? indicatorLabel(indicator.definition.source, definition.title) : undefined;
    const rawMeta = entry.feed.indicators.get(indicator.id)?.meta ?? [];
    const seenOutputs = new Set<string>();
    const plots: { id: string; label: string; sameId: boolean }[] = [];
    for (const meta of rawMeta) {
      if (meta.kind === "plot") {
        if (seenOutputs.has(meta.id)) continue;
        seenOutputs.add(meta.id);
        plots.push({
          id: meta.id,
          label: indicatorLabel(indicator.definition.source, meta.title ?? meta.id),
          sameId: meta.id === indicator.definition.id,
        });
      } else if (meta.kind === "candle" || meta.kind === "bar") {
        const baseLabel = indicatorLabel(indicator.definition.source, meta.title ?? meta.id);
        const ohlcParts: readonly [string, string][] = [
          ["close", t.c("price", "Close")],
          ["open", t("Open")],
          ["high", t("High")],
          ["low", t("Low")],
        ];
        for (const [part, partLabel] of ohlcParts) {
          const outId = `${meta.id} (${part})`;
          if (seenOutputs.has(outId)) continue;
          seenOutputs.add(outId);
          plots.push({
            id: outId,
            label: `${baseLabel} (${partLabel})`,
            sameId: false,
          });
        }
      }
    }
    if (plots.length === 0 && indicator.definition.source === "derived") {
      plots.push({ id: "value", label: name, sameId: false });
    }
    for (const plot of plots) {
      const label = formatConditionSourceLabel(name, plot.label, {
        singlePlot: plots.length === 1,
        sameId: plot.sameId,
        customName,
        fullTitle,
      });
      sources.set(`ind:${indicator.id}:${plot.id}`, {
        label,
        operand: { kind: "indicator", definition: indicator.definition, params: indicator.params, output: plot.id },
      });
    }
    if (alertConditions) for (const condition of definition?.alertConditions ?? [])
      sources.set(`ac:${indicator.id}:${condition}`, {
        label: formatConditionSourceLabel(name, condition, { singlePlot: false, sameId: false, customName }),
        operand: { kind: "alertcondition", definition: indicator.definition, params: indicator.params, condition },
      });
  }
  return sources;
}

/** Canonical comparison key for operands so param key order or missing defaults never break matching. */
export function canonicalOperandKey(operand: Operand): string {
  if (operand.kind === "price") return `price:${operand.field}`;
  if (operand.kind === "value") return `value:${operand.value}`;
  if (operand.kind === "drawing") return `drawing:${operand.chartId}/${operand.drawingId}`;
  const sortedParams = Object.keys(operand.params ?? {})
    .filter(key => operand.params[key] !== undefined && operand.params[key] !== null)
    .sort()
    .map(key => [key, operand.params[key]]);
  const tail = operand.kind === "alertcondition" ? operand.condition : operand.output;
  return JSON.stringify([operand.kind, operand.definition.source, operand.definition.id, tail, sortedParams]);
}

export function matchOperandSource(operand: Operand | null | undefined, sources: Sources): string {
  if (!operand || operand.kind === "value") return "value";
  const targetKey = canonicalOperandKey(operand);
  const exact = [...sources].find(([, item]) => canonicalOperandKey(item.operand) === targetKey);
  if (exact) return exact[0];
  // Fallback: match same indicator/output/condition if only omitted default params differ.
  if (operand.kind === "indicator" || operand.kind === "alertcondition") {
    const loose = [...sources].find(([, item]) => {
      const other = item.operand;
      if (other.kind !== operand.kind) return false;
      if (other.definition.source !== operand.definition.source || other.definition.id !== operand.definition.id) return false;
      const sameOutput = operand.kind === "alertcondition"
        ? other.kind === "alertcondition" && other.condition === operand.condition
        : other.kind === "indicator" && other.output === operand.output;
      if (!sameOutput) return false;
      const a = operand.params ?? {}, b = other.params ?? {};
      const sharedKeys = Object.keys(a).filter(k => k in b && a[k] !== undefined && b[k] !== undefined);
      return sharedKeys.every(k => a[k] === b[k]);
    });
    if (loose) return loose[0];
  }
  return "value";
}

export function NumericDraftInput({ value, onCommit, min, max, integer, ariaLabel, suffix }: {
  value: number; onCommit(next: number): void; min?: number; max?: number; integer?: boolean; ariaLabel: string; suffix?: string;
}) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => {
    const parsed = Number(draft);
    if (draft === "" || !Number.isFinite(parsed) || parsed !== value) setDraft(String(value));
  }, [value]);
  return <TxInput numeric type="number" step={integer ? 1 : "any"} min={min} max={max} aria-label={ariaLabel} suffix={suffix} value={draft}
    onChange={event => {
      const raw = event.target.value;
      setDraft(raw);
      if (raw.trim() === "" || raw === "-" || raw === "." || raw === "-.") return;
      const parsed = Number(raw);
      if (!Number.isFinite(parsed)) return;
      const next = integer ? Math.round(parsed) : parsed;
      const clamped = max !== undefined ? Math.min(max, next) : next;
      if (min === undefined || clamped >= min) onCommit(clamped);
    }}
    onBlur={() => {
      const raw = draft.trim();
      const next = Number(raw);
      if (!raw || !Number.isFinite(next) || (min !== undefined && next < min) || (max !== undefined && next > max)) setDraft(String(value));
    }} />;
}

/** The left side offers alertconditions too; a side compared against offers values instead. */
function OperandPick({ label, sources, value, onChange, allowValue }: { label: string; sources: Sources; value: Operand | null; onChange(value: Operand): void; allowValue: boolean }) {
  if (allowValue) sources = new Map([...sources].filter(([, item]) => item.operand.kind !== "alertcondition"));
  return <div className="chart-style-row">
    <TxSelect aria-label={label} value={matchOperandSource(value, sources)} onChange={event => onChange(event.target.value === "value" ? { kind: "value", value: value?.kind === "value" ? value.value : 0 } : sources.get(event.target.value)!.operand)}>
      {allowValue && <option value="value">{t("Value")}</option>}
      {[...sources].map(([id, item]) => <option key={id} value={id}>{item.label}</option>)}
    </TxSelect>
    {value?.kind === "value" && <NumericDraftInput value={value.value} ariaLabel={t("{label} value", { label })}
      onCommit={next => onChange({ kind: "value", value: next })} />}
  </div>;
}

/** `last`: the latest price, what a new value side starts from. */
export function ConditionFields({ condition, sources, last, onChange }: { condition: Condition; sources: Sources; last: number; onChange(condition: Condition): void }) {
  const shape = OPS.find(item => item.op === condition.op)!;
  const firing = condition.left.kind === "alertcondition";
  const isDrawingLeft = condition.left.kind === "drawing";
  const set = (change: Partial<Condition>) => onChange({ ...condition, ...change });
  const setLeft = (left: Operand) => {
    if (left.kind === "alertcondition") onChange({ left, op: "triggered", right: null, right2: null, amount: null, bars: null });
    else if (firing || (left.kind === "drawing" && shape.amount)) onChange({ left, op: "crossing", right: { kind: "value", value: last }, right2: null, amount: null, bars: null });
    else set({ left });
  };
  const setOp = (op: ConditionOp) => {
    const next = OPS.find(item => item.op === op)!;
    set({ op, right: next.right ? condition.right ?? { kind: "value", value: last } : null,
      right2: next.right === 2 ? condition.right2 ?? { kind: "value", value: last * 0.98 } : null,
      amount: next.amount ? condition.amount ?? 1 : null, bars: next.amount ? condition.bars ?? 1 : null });
  };
  return <div className="chart-condition">
    <OperandPick label={t("Source")} sources={sources} value={condition.left} onChange={setLeft} allowValue={false} />
    <OperatorPicker choices={OPS.filter(item => (item.op === "triggered") === firing && !(isDrawingLeft && item.amount))}
      value={condition.op} onChange={setOp} />
    {shape.right >= 1 && <OperandPick label={shape.right === 2 ? t("Upper bound") : t("Against")} sources={sources} value={condition.right ?? null} onChange={right => set({ right })} allowValue />}
    {shape.right === 2 && <OperandPick label={t("Lower bound")} sources={sources} value={condition.right2 ?? null} onChange={right2 => set({ right2 })} allowValue />}
    {shape.amount && <div className="chart-style-row">
      <NumericDraftInput value={condition.amount ?? 1} ariaLabel={t("Amount")} onCommit={amount => set({ amount })} />
      <span className="chart-muted">{t("within")}</span>
      <NumericDraftInput value={condition.bars ?? 1} min={1} ariaLabel={t("Number of bars")} suffix={t("bars")} onCommit={bars => set({ bars: Math.max(1, Math.round(bars)) })} />
    </div>}
  </div>;
}
