import type { createLayoutSyncDispatcher, SyncableBinding } from "@talyx/sdk";
import type { IChartApi, ISeriesApi, UTCTimestamp } from "lightweight-charts";
import type { Period } from "./periods";
import type { Bar } from "./types";

export type ChartLink = {
  bindings: Map<string, SyncableBinding>;
  dispatcher: ReturnType<typeof createLayoutSyncDispatcher>;
};
export type LinkTarget = { id: string; symbol: string; link: ChartLink; period: Period };

const duration = (p: Period) => Math.max(1,p) * 60000;

// Half-open trading buckets. Never project a missing minute or the lunch break onto a stale bar.
export function indexAt(bars: Bar[], period: Period, t: number) {
  let lo = 0, hi = bars.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (bars[mid][0] <= t) lo = mid + 1;
    else hi = mid;
  }
  return lo && t < bars[lo - 1][0] + duration(period) ? lo - 1 : -1;
}

export function overlapping(bars: Bar[], period: Period, start: number, end: number) {
  const first = bars.findIndex(b => b[0] + duration(period) > start);
  if (first < 0 || bars[first][0] >= end) return null;
  let last = first;
  while (last + 1 < bars.length && bars[last + 1][0] < end) last++;
  return {from:first - .5, to:last + .5};
}

export function attachLink({id, symbol, period, link}: LinkTarget, el: HTMLElement, chart: IChartApi,
  series: ISeriesApi<"Candlestick"> | ISeriesApi<"Line">, rows: () => Bar[], hover: (bar?: Bar, guide?: number) => void) {
  const {bindings, dispatcher} = link;
  const scale = chart.timeScale();
  let projected = false, dragging = false, wheelUntil = 0;
  const reset = () => {
    if (!projected) return;
    projected = false;
    chart.clearCrosshairPosition();
    hover();
  };
  function apply(range: {from: number; to: number}) {
    dragging = false;
    wheelUntil = 0;
    scale.setVisibleLogicalRange(range);
  }
  const binding: SyncableBinding = {
    syncCrosshair(cursor) {
      const bars = rows();
      const bar = cursor && bars[indexAt(bars, period, cursor.time)];
      if (!cursor || !bar) return reset();
      const t = bar[0] / 1000 as UTCTimestamp;
      const x = scale.timeToCoordinate(t);
      if (x === null || x < 0 || x > scale.width()) return reset();
      projected = true;
      if (cursor.priceKey === symbol) {
        chart.setCrosshairPosition(cursor.price ?? bar[4], t, series);
        hover(bar);
      } else {
        // Different instruments share time but do not share a price axis.
        chart.clearCrosshairPosition();
        hover(bar, x);
      }
    },
    syncTimeTo(t) {
      const at = indexAt(rows(), period, t);
      const range = scale.getVisibleLogicalRange();
      if (at < 0 || !range) return;
      const half = (range.to - range.from) / 2;
      apply({from:at - half, to:at + half});
    },
    view: {syncDateRange(from, to) {
      const range = overlapping(rows(), period, from, to);
      if (range) apply(range);
    }},
    anchorToLatest() {
      dragging = false;
      wheelUntil = 0;
      scale.scrollToPosition(0, false);
    },
  };
  bindings.set(id, binding);
  chart.subscribeCrosshairMove(e => {
    if (!e.sourceEvent) return;
    projected = false;
    const time = Number(e.time) * 1000;
    const bar = rows()[indexAt(rows(), period, time)];
    hover(bar);
    dispatcher.crosshair(id, bar && e.point ? {
      time, price:series.coordinateToPrice(e.point.y), priceKey:symbol,
    } : null);
  });
  const leave = () => {
    projected = false;
    chart.clearCrosshairPosition();
    hover();
    dispatcher.crosshair(id, null);
  };
  chart.subscribeClick(e => {
    const src = e.sourceEvent;
    if (src && (src.altKey || src.shiftKey || src.ctrlKey || src.metaKey)) return;
    if (e.time) dispatcher.timeClick(id, Number(e.time) * 1000);
  });
  // Chart resizes, data refreshes and peer navigation also emit range changes asynchronously.
  // Only broadcast range changes originating from input on this plot.
  const down = () => { dragging = true; };
  const up = () => { dragging = false; };
  const wheel = () => { wheelUntil = performance.now() + 180; };
  el.addEventListener("pointerleave", leave);
  el.addEventListener("pointerdown", down, true);
  window.addEventListener("pointerup", up);
  window.addEventListener("pointercancel", up);
  el.addEventListener("wheel", wheel, {capture:true, passive:true});
  scale.subscribeVisibleLogicalRangeChange(range => {
    if (!range || (!dragging && performance.now() >= wheelUntil)) return;
    const bars = rows();
    const first = bars[Math.max(0, Math.ceil(range.from))], last = bars[Math.min(bars.length-1, Math.floor(range.to))];
    if (!first || !last || last[0] < first[0]) return;
    const fromTime = first[0], toTime = last[0] + duration(period);
    dispatcher.visibleRange(id, {fromTime, toTime, centerTime: (fromTime + toTime) / 2});
  });
  return () => {
    el.removeEventListener("pointerleave", leave);
    el.removeEventListener("pointerdown", down, true);
    window.removeEventListener("pointerup", up);
    window.removeEventListener("pointercancel", up);
    el.removeEventListener("wheel", wheel, true);
    if (bindings.get(id) === binding) bindings.delete(id);
    dispatcher.crosshair(id, null);
  };
}
