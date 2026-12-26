/* The overlay a panel has open, one at a time (store.overlays). */
import { ModuleView, type Json, type ModuleContext } from "@talyx/sdk";
import { openOverlay, retryChart, store, useStore } from "../store";
import { SymbolSearch } from "./SymbolSearch";
import { IndicatorsDialog } from "./IndicatorsDialog";
import { GoToDialog } from "./GoToDialog";
import { ReplayDateDialog } from "./ReplayDateDialog";
import { IndicatorSettings } from "./IndicatorSettings";
import { DrawingSettings } from "./DrawingSettings";
import { AlertDialog } from "./AlertDialog";
import { ChartSettings } from "./ChartSettings";

export function Overlays({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const overlay = useStore(state => state.overlays[panelId] ?? null);
  if (!overlay) return null;
  switch (overlay.kind) {
    case "symbol": return <SymbolSearch ctx={ctx} panelId={panelId} mode={overlay.mode} query={overlay.query} watchlistId={overlay.mode === "watchlist" ? overlay.watchlistId : undefined} />;
    case "indicators": return <IndicatorsDialog ctx={ctx} panelId={panelId} />;
    case "indicatorSettings": return <IndicatorSettings ctx={ctx} panelId={panelId} chartId={overlay.chartId} indicatorId={overlay.indicatorId} />;
    case "drawingSettings": return <DrawingSettings ctx={ctx} panelId={panelId} chartId={overlay.chartId} drawingId={overlay.drawingId} tab={overlay.tab} />;
    case "alert": return <AlertDialog key={overlay.alertId ?? (overlay.cloneFromAlertId ? `clone:${overlay.cloneFromAlertId}` : `new:${overlay.chartId}:${overlay.drawingId ?? ""}:${overlay.price ?? ""}`)} ctx={ctx} panelId={panelId} chartId={overlay.chartId} alertId={overlay.alertId} cloneFromAlertId={overlay.cloneFromAlertId} initialError={overlay.initialError} price={overlay.price} drawingId={overlay.drawingId} />;
    case "goto": return <GoToDialog key={overlay.chartId} panelId={panelId} chartId={overlay.chartId} />;
    case "replayDate": return <ReplayDateDialog key={overlay.chartId} ctx={ctx} panelId={panelId} chartId={overlay.chartId} />;
    case "settings": return <ChartSettings ctx={ctx} panelId={panelId} chartId={overlay.chartId} />;
    case "remedy":
      if (!overlay.remedy.view) return null;
      return (
        <ModuleView
          context={ctx}
          id={overlay.remedy.view}
          props={(overlay.remedy.props ?? {}) as Json}
          on={{
            completed: () => {
              if (store.getState().overlays[panelId]?.kind === "remedy") openOverlay(panelId, null);
              if (overlay.onCompleted) overlay.onCompleted();
              else retryChart(ctx, overlay.chartId);
            },
            cancelled: () => openOverlay(panelId, null),
            failed: () => undefined,
          }}
        />
      );
  }
}
