import { t } from "../i18n";
/* Chart type: the current type's glyph on the top bar; starred types beside it; every type in a picker with stars. */
import { useState } from "react";
import { TxButton, TxPopover, TxTooltip, type ModuleContext } from "@talyx/sdk";
import { CHART_TYPES, type ChartType } from "../engine/mainSeries";
import { commit, toggleFavorite, useStore } from "../store";
import { isFootprintSupportedForInstrument } from "../chart/footprintController";
import { ChartTypeGlyph } from "../chart/icons";
import { StarList } from "./StarList";

export function chartTypeName(type: ChartType): string {
  const names: Record<ChartType, string> = {
    bars: t("Bars"), candles: t("Candles"), hollow_candles: t("Hollow candles"), columns: t("Columns"), line: t("Line"), line_markers: t("Line with markers"),
    step_line: t("Step line"), area: t("Area"), hlc_area: t("HLC area"), baseline: t("Baseline"), high_low: t("High-low"), heikin_ashi: t("Heikin Ashi"), renko: t("Renko"),
    line_break: t("Line break"), kagi: t("Kagi"), point_figure: t("Point & figure"), range: t.c("chart_type", "Range"), footprint: t("Volume footprint"),
  };
  return names[type];
}

export const CHART_TYPE_NAMES = new Proxy({} as Record<ChartType, string>, {
  get: (_target, prop: string) => chartTypeName(prop as ChartType),
});
const GROUPS: ChartType[][] = [
  ["bars", "candles", "hollow_candles"],
  ["columns", "line", "line_markers", "step_line"],
  ["area", "hlc_area", "baseline"],
  ["high_low"],
  ["heikin_ashi", "renko", "line_break", "kagi", "point_figure", "range"],
];

export function ChartTypes({ ctx, panelId, chartId, current }: { ctx: ModuleContext; panelId: string; chartId: string; current: ChartType }) {
  const favorites = useStore(state => state.layouts[panelId].favorites.chartTypes);
  const instrument = useStore(state => state.charts[chartId]?.chart?.document.instrument);
  const caps = useStore(state => instrument ? state.capabilities[instrument.instrumentId] : undefined);
  const [open, setOpen] = useState(false);
  const allowFootprint = !instrument || isFootprintSupportedForInstrument(instrument, caps);
  const pick = (type: string) => void commit(ctx, chartId, [{ type: "chart_type.set", chartType: type as ChartType }]);
  const pinned = CHART_TYPES.filter(type => favorites.includes(type) && type !== current && (allowFootprint || type !== "footprint"));
  const groups = [
    ...GROUPS.map(types => ({ name: null as string | null, rows: types.map(id => ({ id, label: chartTypeName(id), glyph: <ChartTypeGlyph type={id} />, starred: favorites.includes(id) })) })),
    ...(allowFootprint
      ? [{ name: t("Order flow"), rows: [{ id: "footprint", label: chartTypeName("footprint"), glyph: <ChartTypeGlyph type="footprint" />, starred: favorites.includes("footprint") }] }]
      : []),
  ];
  return <>
    <TxPopover open={open} onOpenChange={setOpen} label={t("Chart type")}
      trigger={<TxButton variant="tool" size="sm" aria-label={t("Chart type: {value}", { value: chartTypeName(current) })}><ChartTypeGlyph type={current} /></TxButton>}>
      <StarList current={current} onStar={id => toggleFavorite(panelId, "chartTypes", id)} onPick={id => { setOpen(false); pick(id); }} groups={groups} />
    </TxPopover>
    {pinned.map(type => <TxTooltip key={type} label={chartTypeName(type)}>
      <TxButton variant="tool" size="sm" aria-label={chartTypeName(type)} onClick={() => pick(type)}><ChartTypeGlyph type={type} /></TxButton>
    </TxTooltip>)}
  </>;
}
