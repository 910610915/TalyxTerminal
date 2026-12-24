import { t } from "../i18n";
import { tokenValue } from "@talyx/sdk";
import { AreaSeries, LineSeries, LineStyle, LineType, createSeriesMarkers, createTextWatermark,
  type ISeriesApi, type ISeriesMarkersPluginApi, type ITextWatermarkPluginApi, type SeriesMarker, type SeriesType } from "lightweight-charts";
import type { ResearchLayer, ResearchMarker, ResearchPoint } from "../../public/ts/types";
import { failure } from "@talyx/sdk";
import type { Pane, SavedLayer } from "../wire";
import type { ChartView } from "./ChartView";
import { chartColors, withAlpha, type ChartColors } from "./theme";
import { upperBound } from "./timeMap";

export function matchesLayer(layer: Pick<ResearchLayer, "instrumentId" | "adjustment">, instrument: string, adjustment: string) {
  return layer.instrumentId === instrument && layer.adjustment === adjustment;
}

const paneId = (layer: string, pane: string) => pane === "price" ? pane : JSON.stringify([layer, pane]);

export function checkLayerSize(layer: ResearchLayer): void {
  function limit(name: string, count: number, maximum: number) {
    if (count > maximum) throw failure("too_large", t("{name} contains {count} entries, {value} over the {maximum} limit", { name, count, value: count - maximum, maximum }));
  }
  const inlineMarkers = Array.isArray(layer.markers) ? layer.markers.length : 0;
  limit(t("Trade markers"), inlineMarkers, 20_000);
  for (const series of layer.series) limit(series.name, series.points.length, 200_000);
}

export function layerPanes(panes: Pane[], layers: readonly Pick<SavedLayer, "id" | "panes">[]): Pane[] {
  const extra = (position: "above" | "below") => layers.flatMap(layer => layer.panes.filter(pane => pane.position === position)
    .map(pane => ({ id: paneId(layer.id, pane.key), height: position === "above" ? 2 : 1, collapsed: false })));
  return [...extra("above"), ...panes, ...extra("below")];
}

/** Effective inclusive end of a research window, covering intraday instants inside the final bar. */
function windowEnd(times: readonly number[], end: number, closeTimes?: readonly number[]): number {
  if (!closeTimes || !times.length) return end;
  const lastIdx = upperBound(times, end) - 1;
  if (lastIdx < 0 || lastIdx >= closeTimes.length) return end;
  const close = closeTimes[lastIdx];
  return close > end ? Math.max(end, close - 1) : end;
}

/** Dates are aligned against the actual Market opens, including exchange holidays and changes in UTC offset. */
export function alignedPoints(
  times: readonly number[],
  points: ResearchPoint[],
  start: number,
  end: number,
  closeTimes?: readonly number[],
  cutoffMs?: number | null,
) {
  const rawEnd = windowEnd(times, end, closeTimes);
  const effectiveEnd = cutoffMs !== null && cutoffMs !== undefined ? Math.min(rawEnd, cutoffMs) : rawEnd;
  const values = new Map<number, { instant: number; value: number | null }>();
  for (const point of points) {
    const instant = Date.parse(point.time);
    if (instant < start || instant > effectiveEnd) continue;
    const index = upperBound(times, instant) - 1;
    if (index < 0) continue;
    const open = times[index], previous = values.get(open);
    if (!previous || previous.instant <= instant) values.set(open, { instant, value: point.value });
  }
  return [...values].sort(([a], [b]) => a - b).map(([time, point]) => point.value === null ? { time } : { time, value: point.value });
}

export function alignedMarkers(
  times: readonly number[],
  markers: ResearchMarker[],
  start: number,
  end: number,
  closeTimes?: readonly number[],
  cutoffMs?: number | null,
) {
  const rawEnd = windowEnd(times, end, closeTimes);
  const effectiveEnd = cutoffMs !== null && cutoffMs !== undefined ? Math.min(rawEnd, cutoffMs) : rawEnd;
  return markers.flatMap(marker => {
    const instant = Date.parse(marker.time);
    if (instant < start || instant > effectiveEnd) return [];
    const index = upperBound(times, instant) - 1;
    return index < 0 ? [] : [{ open: times[index], instant, marker }];
  }).sort((a, b) => a.instant - b.instant);
}

export interface ResearchReadoutEntry {
  time: number;
  value: number;
}

/** Resolve the research overlay value at `time`, falling back to the latest valid aligned point at or before `time`
    (or the final valid point when unhovered) so the default overlay readout never shows "—" on newer or intraday bars. */
export function lookupResearchValue(
  entries: readonly ResearchReadoutEntry[],
  time: number | undefined,
  unhovered: boolean,
): number | undefined {
  if (!entries.length) return undefined;
  if (time === undefined) return unhovered ? entries[entries.length - 1].value : undefined;
  let lo = 0;
  let hi = entries.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    if (entries[mid].time <= time) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  if (found >= 0) return entries[found].value;
  return unhovered ? entries[entries.length - 1].value : undefined;
}

export type ResearchDrawHandle = (() => void) & {
  /** Replace rendered trade markers smoothly (used by viewport-sliced large markerFile layers). */
  setMarkers(externalMarkers: readonly ResearchMarker[]): void;
};

function appendResearchMarkers(
  markers: readonly ResearchMarker[],
  times: readonly number[],
  start: number,
  end: number,
  closeTimes: readonly number[] | undefined,
  cutoffMs: number | null | undefined,
  palette: ChartColors,
  targetSeries: SeriesMarker<number>[],
  targetFills: Map<number, string[]>,
): void {
  for (const { open, marker } of alignedMarkers(times, [...markers], start, end, closeTimes, cutoffMs)) {
    const buy = marker.side === "buy";
    targetSeries.push({
      time: open,
      position: buy ? "belowBar" : "aboveBar",
      shape: buy ? "arrowUp" : "arrowDown",
      color: buy ? palette.up : palette.down,
    });
    const details = targetFills.get(open) ?? [];
    details.push(`${buy ? t("Buy") : t("Sell")} ${marker.quantity} @ ${marker.price}`);
    targetFills.set(open, details);
  }
}

function createResearchWatermarks(
  view: ChartView,
  legends: Map<string, { title: string; names: string[]; entries: ResearchReadoutEntry[][] }>,
  indexes: Map<string, number>,
  fills: Map<number, string[]>,
  palette: ChartColors,
): { watermarks: ITextWatermarkPluginApi<number>[]; updates: ((time: number | undefined, unhovered: boolean) => void)[] } {
  const labelStyle = { color: palette.text, fontSize: palette.fontSize, fontFamily: tokenValue("--tx-font") };
  const watermarks: ITextWatermarkPluginApi<number>[] = [];
  const updates = [...legends].map(([id, legend]) => {
    const mark = createTextWatermark(view.chart.panes()[indexes.get(id)!], {
      horzAlign: "left", vertAlign: id === "price" ? "bottom" : "top", lines: [],
    });
    watermarks.push(mark);
    return (time: number | undefined, unhovered: boolean) => {
      const fields = legend.names.map((name, i) => {
        const value = lookupResearchValue(legend.entries[i], time, unhovered);
        return `${name} ${value === undefined ? "—" : value.toLocaleString("en-US", {maximumFractionDigits: Math.abs(value) >= 1 ? 2 : 4})}`;
      });
      const title = legend.names.length === 1 && legend.names[0] === legend.title ? "" : legend.title;
      // One line per series: the watermark scales a line down to the pane width, so a joined line shrinks on narrow charts.
      const texts = [[title, fields[0]].filter(Boolean).join("  ·  "), ...fields.slice(1), ...(id === "price" && time !== undefined ? fills.get(time) ?? [] : [])];
      mark.applyOptions({ lines: texts.filter(Boolean).map(text => ({ text, ...labelStyle })) });
    };
  });
  return { watermarks, updates };
}

/** Render supplied values without recomputing them. The embed and document use this same overlay. */
export function drawResearch(
  view: ChartView,
  layers: ResearchLayer[],
  panes: Pane[],
  times: readonly number[],
  closeTimes?: readonly number[],
  colors?: ChartColors,
  cutoffMs?: number | null,
): ResearchDrawHandle {
  const indexes = new Map(panes.map((pane, index) => [pane.id, index]));
  const palette = colors ?? chartColors(), outputs: ISeriesApi<SeriesType, number>[] = [];
  const fills = new Map<number, string[]>(), inlineSeriesMarkers: SeriesMarker<number>[] = [];
  const inlineFills = new Map<number, string[]>();
  const legends = new Map<string, { title: string; names: string[]; entries: ResearchReadoutEntry[][] }>();
  let minStart = Number.POSITIVE_INFINITY, maxEnd = Number.NEGATIVE_INFINITY, hasExternalMarkerLayer = false;

  for (const layer of layers) {
    const start = Date.parse(layer.window.from), end = Date.parse(layer.window.to);
    if (Number.isFinite(start)) minStart = Math.min(minStart, start);
    if (Number.isFinite(end)) maxEnd = Math.max(maxEnd, end);
    const layerMeta = layer as ResearchLayer & { markerFile?: unknown; hasMarkerFile?: boolean; markerCount?: number | null };
    if (layerMeta.markerFile || layerMeta.hasMarkerFile || ((layerMeta.markerCount ?? 0) > 0 && !(layer.markers?.length))) {
      hasExternalMarkerLayer = true;
    }
    let dataColor = 0;
    for (const pane of layer.panes) legends.set(paneId(layer.id, pane.key), { title: pane.title, names: [], entries: [] });
    for (const series of layer.series) {
      const id = paneId(layer.id, series.pane), index = indexes.get(id)!;
      const color = series.role === "data" ? palette.series[dataColor++ % palette.series.length]
        : series.role === "main" ? palette.text : palette.textMuted;
      const options = { priceScaleId: view.side, lastValueVisible: false, priceLineVisible: false,
        lineWidth: series.role === "main" ? 2 as const : 1 as const, lineStyle: series.role === "compare" ? LineStyle.Dashed : LineStyle.Solid };
      const output = series.style === "area" ? view.chart.addSeries(AreaSeries, { ...options, lineColor: color,
        topColor: withAlpha(color, 0.28), bottomColor: withAlpha(color, 0.02) }, index)
        : view.chart.addSeries(LineSeries, { ...options, color, lineType: series.style === "step" ? LineType.WithSteps : LineType.Simple }, index);
      const data = alignedPoints(times, series.points, start, end, closeTimes, cutoffMs);
      output.setData(data);
      outputs.push(output);
      if (!legends.has(id)) legends.set(id, { title: "", names: [], entries: [] });
      const legend = legends.get(id)!;
      legend.names.push(series.name);
      legend.entries.push(
        data.filter((row): row is { time: number; value: number } => "value" in row && typeof row.value === "number" && Number.isFinite(row.value)),
      );
    }
    appendResearchMarkers(layer.markers ?? [], times, start, end, closeTimes, cutoffMs, palette, inlineSeriesMarkers, inlineFills);
  }

  for (const [k, v] of inlineFills) fills.set(k, [...v]);
  let plugin: ISeriesMarkersPluginApi<number> | null = inlineSeriesMarkers.length
    ? createSeriesMarkers(view.main, [...inlineSeriesMarkers].sort((a, b) => a.time - b.time))
    : null;
  if ((fills.size || hasExternalMarkerLayer) && !legends.has("price")) {
    legends.set("price", { title: "", names: [], entries: [] });
  }
  const { watermarks, updates } = createResearchWatermarks(view, legends, indexes, fills, palette);
  let lastIndex: number | undefined, lastUnhovered: boolean | undefined, disposed = false;
  const show = (index: number | null, force = false) => {
    const unhovered = index === null;
    const row = index ?? times.length - 1;
    if (!force && row === lastIndex && unhovered === lastUnhovered) return;
    lastIndex = row;
    lastUnhovered = unhovered;
    updates.forEach(update => update(times[row], unhovered));
  };
  show(null);
  const stop = view.onReadout(index => show(index));

  const setMarkers = (externalMarkers: readonly ResearchMarker[]) => {
    if (disposed) return;
    const combined: SeriesMarker<number>[] = [...inlineSeriesMarkers];
    fills.clear();
    for (const [k, v] of inlineFills) fills.set(k, [...v]);
    const effStart = Number.isFinite(minStart) ? minStart : (times[0] ?? 0);
    const effEnd = Number.isFinite(maxEnd) ? maxEnd : (times[times.length - 1] ?? Number.MAX_SAFE_INTEGER);
    appendResearchMarkers(externalMarkers, times, effStart, effEnd, closeTimes, cutoffMs, palette, combined, fills);
    combined.sort((a, b) => a.time - b.time);
    if (plugin) plugin.setMarkers(combined);
    else if (combined.length > 0) plugin = createSeriesMarkers(view.main, combined);
    show(lastUnhovered ? null : (lastIndex ?? null), true);
  };

  const cleanup = () => {
    disposed = true;
    stop();
    plugin?.detach();
    watermarks.forEach(mark => mark.detach());
    outputs.forEach(series => view.removeSeries(series));
  };
  return Object.assign(cleanup, { setMarkers });
}
