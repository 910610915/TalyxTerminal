import { t } from "../i18n";
/* TradingView's "+" by the price scale: it follows the crosshair's price in the price pane, and a click adds an alert
   at that price. The binding leaves it in place while the pointer moves onto it. */
import { TxIconButton } from "@talyx/sdk";
import { chartEntry, openOverlay, setPricePointer, useStore } from "../store";
import { shownFormat } from "../engine/precision";
import type { ChartBinding } from "./binding";

export function PricePlus({ panelId, chartId, binding, paneTop }: { panelId: string; chartId: string; binding: () => ChartBinding | null; paneTop: number }) {
  const at = useStore(state => state.pricePointerByChart[chartId] ?? null);
  const replaying = useStore(state => Boolean(state.charts[chartId]?.replay?.active));
  const view = binding()?.view;
  if (!at || !view || replaying) return null;
  const add = () => {
    const entry = chartEntry(chartId), precision = shownFormat(entry.feed.priceFormat, entry.chart!.document.display.precision).precision;
    setPricePointer(chartId, null);
    openOverlay(panelId, { kind: "alert", chartId, price: Number(at.price.toFixed(precision)) });
  };
  const xShift = view.side === "left" ? "-35%" : "35%";
  return <div className="chart-price-plus" data-side={view.side} style={{ transform: `translate3d(${xShift}, calc(${paneTop + at.y}px - 50%), 0)`, [view.side]: view.axisWidth() }} onMouseLeave={() => setPricePointer(chartId, null)}>
    <TxIconButton size="sm" icon="plus" label={t("Add alert at this price")} onClick={add} />
  </div>;
}
