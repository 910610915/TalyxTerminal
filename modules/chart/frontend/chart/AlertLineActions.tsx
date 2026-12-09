import { useEffect, useMemo, useRef } from "react";
/* The settings button beside each alert line's price label: clicking opens the alert in the alert dialog (TradingView's
   gear beside the scale's alert label). Positioning is event-driven from ChartView paint/scale/layout callbacks (never an
   idle 60Hz requestAnimationFrame loop), and unchanged style writes are skipped. */
import { TxIconButton } from "@talyx/sdk";
import { t } from "../i18n";
import { linesFromAlerts } from "../engine/alertLines";
import type { PaneRect } from "../engine/paneLayout";
import type { ScaleSide } from "../engine/chartViewScale";
import { openOverlay, useStore } from "../store";
import type { ChartBinding } from "./binding";

/** How far inside the plot's edge the button sits, beside the price label (and the axis width). */
const GAP = 6;

export interface AlertButtonStyleTarget {
  style: {
    visibility: string;
    pointerEvents: string;
    top: string;
    left: string;
    right: string;
  };
}

export interface PlacedAlertButton {
  node: AlertButtonStyleTarget;
  visible: boolean;
  top: string;
  side: ScaleSide;
  offset: string;
}

/** Position each alert-line settings button from current pane coordinates, skipping unchanged DOM style writes. */
export function placeAlertLineButtons(params: {
  buttons: ReadonlyMap<string, AlertButtonStyleTarget>;
  placed: Map<string, PlacedAlertButton>;
  positions: ReadonlyArray<{ key: string; y: number | null }>;
  pane: { top: number; height: number };
  axisWidth: number;
  side: ScaleSide;
}): number {
  const { buttons, placed, positions, pane, axisWidth, side } = params;
  const byKey = new Map<string, number | null>(positions.map(line => [line.key, line.y] as const));
  let writes = 0;
  for (const [key, button] of buttons) {
    const y = byKey.get(key);
    const visible = y !== null && y !== undefined && y >= 0 && y <= pane.height;
    const prev = placed.get(key);
    if (!visible) {
      if (prev && prev.node === button && !prev.visible) continue;
      button.style.visibility = "hidden";
      button.style.pointerEvents = "none";
      placed.set(key, { node: button, visible: false, top: "", side, offset: "" });
      writes += 1;
      continue;
    }
    const top = `${pane.top + y}px`;
    const offset = `${axisWidth + GAP}px`;
    if (prev && prev.node === button && prev.visible && prev.top === top && prev.side === side && prev.offset === offset) continue;
    button.style.visibility = "visible";
    button.style.pointerEvents = "auto";
    button.style.top = top;
    button.style[side] = offset;
    button.style[side === "right" ? "left" : "right"] = "auto";
    placed.set(key, { node: button, visible: true, top, side, offset });
    writes += 1;
  }
  return writes;
}

export interface AlertLineActionsProps {
  panelId: string;
  chartId: string;
  binding: () => Pick<ChartBinding, "view" | "onAlertLayout"> | null;
  pane?: PaneRect;
  viewReady?: boolean;
}

export function AlertLineActions({ panelId, chartId, binding, pane, viewReady }: AlertLineActionsProps) {
  const alerts = useStore(state => state.alerts);
  const instrumentId = useStore(state => state.charts[chartId]?.chart?.document.instrument.instrumentId ?? null);
  const symbol = useStore(state => state.charts[chartId]?.chart?.document.instrument.displaySymbol ?? "");
  const lines = useMemo(() => instrumentId ? linesFromAlerts(Object.values(alerts), instrumentId) : [], [alerts, instrumentId]);
  const host = useRef<HTMLDivElement>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const placed = useRef(new Map<string, PlacedAlertButton>());
  const area = useRef(pane);
  area.current = pane;
  const bind = useRef(binding);
  bind.current = binding;

  const placeRef = useRef<() => void>(() => undefined);
  placeRef.current = () => {
    const view = bind.current()?.view;
    const currentPane = area.current;
    if (!view || !currentPane) return;
    placeAlertLineButtons({
      buttons: buttons.current,
      placed: placed.current,
      positions: view.alertLinePositions(),
      pane: currentPane,
      axisWidth: view.axisWidth(),
      side: view.side,
    });
  };

  useEffect(() => {
    const found = new Map<string, HTMLButtonElement>();
    for (const button of host.current?.querySelectorAll<HTMLButtonElement>("[data-alert-key]") ?? []) {
      found.set(button.dataset.alertKey!, button);
    }
    buttons.current = found;
    for (const key of placed.current.keys()) {
      if (!found.has(key)) placed.current.delete(key);
    }
    placeRef.current();
  }, [lines, pane, viewReady]);

  const hasLines = lines.length > 0;
  useEffect(() => {
    if (!hasLines) return;
    const currentBinding = bind.current();
    if (!currentBinding) return;
    const unsubscribe = currentBinding.onAlertLayout(() => placeRef.current());
    placeRef.current();
    return unsubscribe;
  }, [chartId, hasLines, viewReady]);

  if (!instrumentId) return null;
  return <div ref={host} className="chart-alert-actions-layer">
    {lines.map(line => (
      <TxIconButton
        key={line.key}
        data-alert-key={line.key}
        size="sm"
        icon="settings"
        className="tx-glass chart-alert-line-action"
        label={t("Edit alert on {symbol} at {price}", { symbol, price: line.price })}
        onClick={() => openOverlay(panelId, { kind: "alert", chartId, alertId: line.alertId })}
      />
    ))}
  </div>;
}
