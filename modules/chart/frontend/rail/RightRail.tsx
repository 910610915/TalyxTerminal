import { requestPanelBack, usePanelBack } from "@talyx/sdk";
import { t } from "../i18n";
/* TradingView's right side: an icon bar (watchlist, alerts, object tree and data window) and the panel it opens, which
   can be closed from its icon and dragged wider on its edge. */
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { ChartPaneTrail } from "./paneTrail";
import { TxButton, TxIconButton, TxSplit, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { ChartGlyph } from "../chart/icons";
import { useInstrumentCapabilities } from "../chart/capabilities";
import { setUi, useStore, type PanelUi } from "../store";
import { WatchlistPanel } from "./WatchlistPanel";
import { AlertsPanel } from "./AlertsPanel";
import { ObjectsPanel } from "./ObjectsPanel";

type Panel = NonNullable<PanelUi["rightPanel"]>;
function getPanels(): { id: Panel; icon: "list" | "bell" | "layers"; label: string }[] {
  return [
    { id: "watchlist", icon: "list", label: t("Watchlist") },
    { id: "alerts", icon: "bell", label: t("Alerts") },
    { id: "objects", icon: "layers", label: t("Object tree and data window") },
  ];
}

/** The chart area with the open right panel beside it. */
export function RightPanelSplit({ ctx, panelId, children }: { ctx: ModuleContext; panelId: string; children: ReactNode }) {
  const panels = getPanels();
  const panel = useStore(state => state.ui[panelId]?.rightPanel ?? null);
  const width = useStore(state => state.ui[panelId]?.rightWidth ?? 300);
  const side = panel === "watchlist" ? <WatchlistPanel ctx={ctx} panelId={panelId} /> : panel === "alerts" ? <AlertsPanel ctx={ctx} panelId={panelId} /> : panel === "objects" ? <ObjectsPanel ctx={ctx} panelId={panelId} /> : null;
  return <TxSplit side={side} sideHidden={!panel} sidePosition="end" width={width} onWidth={rightWidth => setUi(panelId, { rightWidth })}
    min={200} max={520} mainMin={200} sideLabel={panels.find(item => item.id === panel)?.label ?? t("Panel")}>{children}</TxSplit>;
}

export function RightRail({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const panels = getPanels();
  const panel = useStore(state => state.ui[panelId]?.rightPanel ?? null);
  const dom = useStore(state => Boolean(state.ui[panelId]?.dom));
  const activeChartId = useStore(state => state.layouts[panelId]?.active);
  const instrumentId = useStore(state => activeChartId ? state.charts[activeChartId]?.chart?.document.instrument.instrumentId : undefined);
  const caps = useInstrumentCapabilities(ctx, instrumentId);
  const domDisabled = caps.loaded && !caps.liveOrderBook;
  const bottom = useStore(state => state.ui[panelId]?.bottomPanel);
  const trail = useRef(new ChartPaneTrail());
  useLayoutEffect(() => {
    trail.current.visit({rightPanel: panel, dom, bottomPanel: bottom});
  }, [panel, dom, bottom]);
  const back = () => {
    const patch = trail.current.back();
    if (!patch) return false;
    setUi(panelId, patch);
    return true;
  };
  usePanelBack(ctx, back);
  const domTip = domDisabled ? t("No live order book for this instrument") : t("DOM ladder");
  return <div className="chart-rail" role="toolbar" aria-label={t("Side panels")} aria-orientation="vertical">
    {(panel || dom || bottom) && <TxIconButton variant="tool" icon="arrow-left" label={t("Back")} onClick={() => requestPanelBack(ctx)} />}
    {panels.map(item => <TxTooltip key={item.id} label={item.label}>
      <TxIconButton variant="tool" icon={item.icon} label={item.label} aria-pressed={panel === item.id}
        onClick={() => setUi(panelId, { rightPanel: panel === item.id ? null : item.id })} />
    </TxTooltip>)}
    <span className="chart-rail-divider" />
    <TxTooltip label={domTip}>
      <span className="chart-rail-slot">
        <TxButton variant="tool" size="sm" className="chart-rail-glyph" aria-label={domTip} aria-pressed={dom}
          disabled={domDisabled}
          onClick={() => setUi(panelId, { dom: !dom })}>
          <ChartGlyph name="dom-ladder" />
        </TxButton>
      </span>
    </TxTooltip>
  </div>;
}
