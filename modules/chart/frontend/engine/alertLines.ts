/* The alert lines on one chart: the alerts that watch its symbol and compare a price field with a value (TradingView
   draws each as a line with its price on the scale). Volume conditions (`field === "volume"`) are excluded because volume
   thresholds are not price levels. A line can be dragged when its alert has exactly one value to change; an alert with
   several values (a channel's two bounds, or several conditions) has no one price to move and is only listed. One alert
   can own several lines, so a line is identified by its own key, not by its alert. */
import type { Alert, AlertSpec, Operand } from "../wire";

export interface AlertLine {
  /** Unique among the chart's lines: an alert with several values has a line at each, and they share its id. */
  key: string;
  alertId: string;
  price: number;
  /** A drag moves the alert's one value; an alert with several values has no one value to move. */
  draggable: boolean;
}

/** A value the alert compares something with: the condition and the operand that holds it. */
interface ValueOperand { condition: number; slot: "right" | "right2"; value: number }

/** Whether an operand represents a chart price level (OHLC), explicitly excluding bar volume. */
function isPriceFieldOperand(operand: Operand): boolean {
  return operand.kind === "price" && operand.field !== "volume";
}

/** Every value an alert is compared with, anywhere in its conditions. */
function valueOperands(alert: Alert): ValueOperand[] {
  const values: ValueOperand[] = [];
  alert.conditions.forEach((condition, index) => {
    for (const slot of ["right", "right2"] as const) {
      const operand = condition[slot];
      if (operand?.kind === "value") values.push({ condition: index, slot, value: operand.value });
    }
  });
  return values;
}

/** The chart's alert lines for an instrument, one per price: every active alert on a series of that instrument that
    compares a price field (not volume) with a value. The same price from two alerts is one line (the first, or a later
    one that can be dragged); an alert with several values stays on the chart, just not draggable. */
export function linesFromAlerts(alerts: readonly Alert[], instrumentId: string): AlertLine[] {
  const lines = new Map<number, AlertLine>();
  for (const alert of alerts) {
    if (alert.state !== "active" || alert.target.kind !== "series" || alert.target.instrument.instrumentId !== instrumentId) continue;
    const draggable = valueOperands(alert).length === 1;
    for (const condition of alert.conditions) {
      if (!isPriceFieldOperand(condition.left)) continue;
      for (const slot of ["right", "right2"] as const) {
        const operand = condition[slot];
        if (operand?.kind !== "value") continue;
        const line = lines.get(operand.value);
        if (!line || (!line.draggable && draggable)) {
          lines.set(operand.value, { key: `${alert.id}:${operand.value}`, alertId: alert.id, price: operand.value, draggable });
        }
      }
    }
  }
  return [...lines.values()].sort((a, b) => a.price - b.price);
}

/** What a dragged line sends: the alert and its revision, with its one value moved and the rest of the spec as it was
    (an update takes the whole spec). */
export interface AlertPriceUpdate { alertId: string; revision: number; spec: AlertSpec }

/** The alert's spec with its one price value moved to `price`; null when there is no single price value to move. */
export function withPrice(alert: Alert, price: number): AlertPriceUpdate | null {
  const values = valueOperands(alert);
  if (values.length !== 1) return null;
  const only = values[0];
  if (!isPriceFieldOperand(alert.conditions[only.condition].left)) return null;
  const conditions = alert.conditions.map((condition, index) => {
    if (index !== only.condition) return condition;
    return only.slot === "right"
      ? { ...condition, right: { kind: "value" as const, value: price } }
      : { ...condition, right2: { kind: "value" as const, value: price } };
  });
  return {
    alertId: alert.id,
    revision: alert.revision,
    spec: {
      target: alert.target,
      conditions,
      frequency: alert.frequency,
      expiresAt: alert.expiresAt,
      message: alert.message,
      name: alert.name,
      channels: { ...alert.channels },
    },
  };
}
