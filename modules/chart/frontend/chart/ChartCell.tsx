import { t } from "../i18n";
/* One chart of a layout: the engine's canvas with its legend over it. The binding does the drawing; React only places it. */
import { useEffect, useRef, useState } from "react";
import { surfacePolarity, type ModuleContext } from "@talyx/sdk";
import type { PaneRect } from "../engine/paneLayout";
import { useStore } from "../store";
import { PRICE_PANE } from "../wire";
import { ChartBinding, type BindingEvents } from "./binding";
import { Legend } from "./Legend";
import { DrawingBar } from "./DrawingBar";
import { ReplayBar, ReplayPicker } from "./Replay";
import { PricePlus } from "./PricePlus";

export interface CellProps {
  ctx: ModuleContext;
  panelId: string;
  chartId: string;
  active: boolean;
  onActivate(): void;
  events: BindingEvents;
  bindings: Map<string, ChartBinding>;
  onIndicatorSettings(chartId: string, indicatorId: string): void;
}

export function ChartCell({ ctx, panelId, chartId, active, onActivate, events, bindings, onIndicatorSettings }: CellProps) {
  const canvas = useRef<HTMLDivElement>(null);
  const ui = useStore(state => state.ui[panelId]);
  const entry = useStore(state => state.charts[chartId]);
  const ready = entry?.chart !== null && entry !== undefined;
  const binding = useRef<ChartBinding | null>(null);
  const [paneRects, setPaneRects] = useState(new Map<string, PaneRect>());
  const [loaded, setLoaded] = useState(() => entry?.feed.loaded ?? false);
  useEffect(() => {
    if (!entry) return;
    setLoaded(entry.feed.loaded);
    return entry.feed.listen(event => {
      if (event.kind === "bars") setLoaded(entry.feed.loaded);
    });
  }, [entry]);
  useEffect(() => {
    if (!ready) return;
    const created = new ChartBinding(canvas.current!, ctx, chartId, ui, events, setPaneRects);
    binding.current = created; bindings.set(chartId, created);
    return () => { created.dispose(); bindings.delete(chartId); binding.current = null; };
  }, [ready, chartId]);
  useEffect(() => { binding.current?.setUi(ui); }, [ui]);
  const loading = !loaded && !entry?.error && entry?.status?.state !== "failed";
  const customBg = entry?.chart?.document.display.appearance?.background;
  const surface = customBg ? surfacePolarity(customBg) : undefined;
  return <div className="chart-cell" data-active={active} data-tx-surface={surface} onMouseDownCapture={onActivate}>
    <div ref={canvas} className="chart-canvas" />
    {loading && <div className="chart-loading" role="status" aria-live="polite">{t("Loading chart…")}</div>}
    <Legend ctx={ctx} panelId={panelId} chartId={chartId} onIndicatorSettings={id => onIndicatorSettings(chartId, id)} rects={paneRects} />
    <DrawingBar ctx={ctx} panelId={panelId} chartId={chartId} />
    {ui.replayPick === chartId && <ReplayPicker ctx={ctx} panelId={panelId} chartId={chartId} binding={() => binding.current} />}
    <ReplayBar ctx={ctx} panelId={panelId} chartId={chartId} />
    <PricePlus panelId={panelId} chartId={chartId} binding={() => binding.current} paneTop={paneRects.get(PRICE_PANE)?.top ?? 0} />
  </div>;
}
