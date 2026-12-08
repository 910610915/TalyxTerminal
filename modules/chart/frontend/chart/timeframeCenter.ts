/* Chart settings › Keep the visible centre when the timeframe changes: the view opens at the time the middle of the
   previous window showed instead of jumping back to the newest bars, so looking back at history survives interval changes. */
import type { ChartDocument } from "../wire";

/** What the decision and the anchor need of a chart: the visible logical range and its time map (ChartView has both). */
export interface CenterableChart {
  visibleRange(): { from: number; to: number } | null;
  timeMap: { toTime(logical: number): number | null };
}

/** The series the engine's bars belong to: a change of either part replaces them. */
export interface BarsIdentity { instrumentId: string; timeframe: string }

/** The time the middle of the view shows (the setting's anchor), or null when the chart has no window to read. */
export function visibleCenterTime(view: CenterableChart | null | undefined): number | null {
  const range = view?.visibleRange();
  if (!view || !range) return null;
  const value = view.timeMap.toTime((range.from + range.to) / 2);
  return value === null ? null : Math.round(value);
}

/** Whether a series change is a change of timeframe on the same instrument with the setting on: only then does the view
    keep its middle. A symbol change (another instrument), a brick change and the first window still open at the newest
    bar; the setting itself keeps the default (the newest bar) when it is off. */
export function keepsCenterOnTimeframe(document: ChartDocument | null | undefined, bars: BarsIdentity): boolean {
  const timeframe = document?.series.timeframe ?? "";
  return document?.display.keepCenterOnTimeframe === true
    && document.series.instrumentId === bars.instrumentId
    && bars.timeframe !== ""
    && timeframe !== ""
    && timeframe !== bars.timeframe;
}
