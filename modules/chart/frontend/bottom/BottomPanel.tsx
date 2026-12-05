import { t } from "../i18n";
/* The bottom panel under the chart (indicator editor) and the Screener launcher opening Market's screener. */
import { useRef } from "react";
import { TxButton, TxIconButton, type ModuleContext } from "@talyx/sdk";
import { setUi, useStore, type PanelUi } from "../store";
import { EditorTab } from "./EditorTab";

type Tab = NonNullable<PanelUi["bottomPanel"]>;
const MIN_HEIGHT = 140;

/** The panel's tabs, for the bottom bar. Screener opens Market's screener panel. */
export function BottomTabs({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const tab = useStore(state => state.ui[panelId].bottomPanel);
  const open = (id: Tab | null) => setUi(panelId, { bottomPanel: id });
  return <div className="chart-bottom-tabs" role="tablist" aria-label={t("Bottom panel")}>
    <TxButton variant="tool" size="sm"
      onClick={() => void ctx.platform.panels.openTarget({ module: "market", panelType: "main", objectId: "screen:" })}>
      {t("Screener")}
    </TxButton>
    <TxButton variant="tool" size="sm" role="tab" aria-selected={tab === "editor"} aria-pressed={tab === "editor"}
      onClick={() => open(tab === "editor" ? null : "editor")}>{t("Editor")}</TxButton>
    {tab && <TxIconButton variant="tool" size="sm" icon="chevron-down" label={t("Close panel")} onClick={() => open(null)} />}
  </div>;
}

export function BottomPanel({ ctx, panelId }: { ctx: ModuleContext; panelId: string }) {
  const tab = useStore(state => state.ui[panelId].bottomPanel);
  const height = useStore(state => state.ui[panelId].bottomHeight);
  const section = useRef<HTMLElement>(null);
  if (!tab) return null;
  return <section ref={section} className="chart-bottom" style={{ height }} aria-label={t("Bottom panel")}>
    <div className="chart-bottom-edge" role="separator" aria-orientation="horizontal" aria-label={t("Bottom panel height")}
      onPointerDown={event => { event.preventDefault(); event.currentTarget.setPointerCapture(event.pointerId); }}
      onPointerMove={event => {
        if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
        const bounds = section.current!.getBoundingClientRect(), room = section.current!.parentElement!.getBoundingClientRect().height - 160;
        setUi(panelId, { bottomHeight: Math.round(Math.max(MIN_HEIGHT, Math.min(room, bounds.bottom - event.clientY))) });
      }}
      onPointerUp={event => event.currentTarget.releasePointerCapture(event.pointerId)} />
    {tab === "editor" && <EditorTab ctx={ctx} panelId={panelId} />}
  </section>;
}
