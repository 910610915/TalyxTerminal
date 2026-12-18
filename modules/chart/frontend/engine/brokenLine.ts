/* Custom Lightweight Charts series for Pine broken plot styles (`plot.style_linebr`, `plot.style_areabr`,
   `plot.style_steplinebr`). Unlike native LineSeries/AreaSeries which bridge across missing/na gaps with diagonal
   segments, this series breaks cleanly wherever a bar is whitespace/na or logical indices are non-adjacent. */
import {
  customSeriesDefaultOptions, LineStyle,
  type CustomData, type CustomSeriesOptions, type CustomSeriesWhitespaceData, type ICustomSeriesPaneRenderer,
  type ICustomSeriesPaneView, type PaneRendererCustomData, type PriceToCoordinateConverter,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import { tokenValue } from "@talyx/sdk";
import { withAlpha } from "./theme";

export type BrokenLineMode = "linebr" | "areabr" | "steplinebr";

export interface BrokenLinePoint extends CustomData<number> {
  value: number;
  color?: string;
  logical?: number;
}

export interface BrokenLineOptions extends CustomSeriesOptions {
  color: string;
  lineWidth: number;
  lineStyle: LineStyle;
  mode: BrokenLineMode;
  clearColor: string;
  histbase: number;
}

export interface BrokenSegment {
  ax: number;
  ay: number;
  bx: number;
  by: number;
  color: string;
}

const LINE_DASH: Record<number, number[]> = {
  [LineStyle.Solid]: [],
  [LineStyle.Dashed]: [6, 4],
  [LineStyle.Dotted]: [2, 3],
  [LineStyle.LargeDashed]: [10, 6],
  [LineStyle.SparseDotted]: [2, 6],
};

/** Resolve bar x-coordinate safely without reading stale/uncomputed coordinates outside `visibleRange`. */
export function safeBarX(
  bars: readonly { x: number }[],
  index: number,
  visFrom: number,
  visTo: number,
  barSpacing: number,
): number {
  if (index < visFrom) return bars[visFrom].x - (visFrom - index) * barSpacing;
  if (index >= visTo) return bars[visTo - 1].x + (index - (visTo - 1)) * barSpacing;
  return bars[index].x;
}

/** Check whether two consecutive entries in `bars` are adjacent (accounting for conflation step when zoomed out). */
export function areAdjacentBrokenPoints(
  first: Partial<BrokenLinePoint> | undefined,
  second: Partial<BrokenLinePoint> | undefined,
  maxStep = 1,
): first is BrokenLinePoint & { value: number } {
  if (!first || !second || first.value === undefined || second.value === undefined) return false;
  if (first.logical !== undefined && second.logical !== undefined) {
    const delta = second.logical - first.logical;
    if (delta < 1 || delta > maxStep) return false;
  }
  return true;
}

export class BrokenLineSeries implements ICustomSeriesPaneView<number, BrokenLinePoint, BrokenLineOptions> {
  private data: PaneRendererCustomData<number, BrokenLinePoint> | null = null;
  private options: BrokenLineOptions | null = null;

  renderer(): ICustomSeriesPaneRenderer {
    return { draw: (target, toY) => this.draw(target, toY) };
  }

  update(data: PaneRendererCustomData<number, BrokenLinePoint>, options: BrokenLineOptions): void {
    this.data = data;
    this.options = options;
  }

  priceValueBuilder(point: BrokenLinePoint): number[] {
    return [point.value];
  }

  isWhitespace(point: BrokenLinePoint | CustomSeriesWhitespaceData<number>): point is CustomSeriesWhitespaceData<number> {
    return (point as BrokenLinePoint).value === undefined;
  }

  defaultOptions(): BrokenLineOptions {
    return {
      ...customSeriesDefaultOptions,
      color: tokenValue("--tx-accent"),
      lineWidth: 1,
      lineStyle: LineStyle.Solid,
      mode: "linebr",
      clearColor: tokenValue("--tx-clear"),
      histbase: 0,
      lastValueVisible: false,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
    } as BrokenLineOptions;
  }

  private draw(target: CanvasRenderingTarget2D, toY: PriceToCoordinateConverter): void {
    const data = this.data, options = this.options;
    if (!data?.visibleRange || !options || !data.bars.length) return;
    const visFrom = data.visibleRange.from, visTo = data.visibleRange.to;
    if (visTo <= visFrom) return;
    const bars = data.bars;
    const spacing = data.barSpacing;
    const start = Math.max(0, visFrom - 1);
    const end = Math.min(bars.length - 1, visTo);

    target.useBitmapCoordinateSpace(({ context, horizontalPixelRatio: hr, verticalPixelRatio: vr, bitmapSize }) => {
      const strokeWidth = Math.max(1, Math.round((options.lineWidth || 1) * hr));
      const dash = (LINE_DASH[options.lineStyle] ?? []).map(v => v * hr);
      const baseCoord = options.mode === "areabr" ? toY(options.histbase) : null;
      const baseY = baseCoord !== null
        ? Math.max(0, Math.min(bitmapSize.height, baseCoord * vr))
        : bitmapSize.height;

      context.save();
      context.lineWidth = strokeWidth;
      context.lineJoin = "round";
      context.lineCap = "round";
      context.setLineDash(dash);

      const maxStep = Math.max(1, data.conflationFactor ?? 1);
      for (let index = start + 1; index <= end; index++) {
        const first = bars[index - 1].originalData as Partial<BrokenLinePoint> | undefined;
        const second = bars[index].originalData as Partial<BrokenLinePoint> | undefined;
        if (!first || !second || !areAdjacentBrokenPoints(first, second, maxStep)) continue;
        const color = second.color ?? options.color;
        if (!color || color === options.clearColor) continue;
        const ay = toY(first.value), by = toY(second.value!);
        if (ay === null || by === null) continue;
        const ax = safeBarX(bars, index - 1, visFrom, visTo, spacing) * hr;
        const bx = safeBarX(bars, index, visFrom, visTo, spacing) * hr;
        const ayPx = ay * vr, byPx = by * vr;

        if (options.mode === "areabr") {
          context.fillStyle = withAlpha(color, 0.25);
          context.beginPath();
          context.moveTo(ax, ayPx);
          context.lineTo(bx, byPx);
          context.lineTo(bx, baseY);
          context.lineTo(ax, baseY);
          context.closePath();
          context.fill();
        }

        context.strokeStyle = color;
        context.beginPath();
        context.moveTo(ax, ayPx);
        if (options.mode === "steplinebr") {
          context.lineTo(bx, ayPx);
          context.lineTo(bx, byPx);
        } else {
          context.lineTo(bx, byPx);
        }
        context.stroke();
      }

      // Draw isolated non-na points (no adjacent left or right neighbor) as a tiny dot so single-bar signals stay visible.
      context.setLineDash([]);
      const radius = Math.max(1.5, strokeWidth * 0.6);
      for (let index = visFrom; index < visTo; index++) {
        const curr = bars[index].originalData as Partial<BrokenLinePoint> | undefined;
        if (!curr || curr.value === undefined) continue;
        const prev = index > 0 ? bars[index - 1].originalData as Partial<BrokenLinePoint> | undefined : undefined;
        const next = index + 1 < bars.length ? bars[index + 1].originalData as Partial<BrokenLinePoint> | undefined : undefined;
        if (areAdjacentBrokenPoints(prev, curr) || areAdjacentBrokenPoints(curr, next)) continue;
        const color = curr.color ?? options.color;
        if (!color || color === options.clearColor) continue;
        const y = toY(curr.value);
        if (y === null) continue;
        context.fillStyle = color;
        context.beginPath();
        context.arc(bars[index].x * hr, y * vr, radius, 0, Math.PI * 2);
        context.fill();
      }

      context.restore();
    });
  }
}
