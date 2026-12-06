/* HLC Area chart type: plots High, Low and Close lines with shaded bands between High–Close and Close–Low. */
import {
  customSeriesDefaultOptions,
  type CustomData, type CustomSeriesOptions, type CustomSeriesWhitespaceData, type ICustomSeriesPaneRenderer,
  type ICustomSeriesPaneView, type PaneRendererCustomData, type PriceToCoordinateConverter,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";

export interface HlcAreaPoint extends CustomData<number> {
  high: number;
  low: number;
  close: number;
}

export interface HlcAreaOptions extends CustomSeriesOptions {
  highLineColor: string;
  lowLineColor: string;
  closeLineColor: string;
  areaTopColor: string;
  areaBottomColor: string;
  lineWidth: number;
}

export class HlcAreaSeries implements ICustomSeriesPaneView<number, HlcAreaPoint, HlcAreaOptions> {
  private data: PaneRendererCustomData<number, HlcAreaPoint> | null = null;
  private options: HlcAreaOptions | null = null;

  renderer(): ICustomSeriesPaneRenderer {
    return { draw: (target, toY) => this.draw(target, toY) };
  }

  update(data: PaneRendererCustomData<number, HlcAreaPoint>, options: HlcAreaOptions): void {
    this.data = data;
    this.options = options;
  }

  priceValueBuilder(point: HlcAreaPoint): number[] {
    return [point.high, point.low, point.close];
  }

  isWhitespace(point: HlcAreaPoint | CustomSeriesWhitespaceData<number>): point is CustomSeriesWhitespaceData<number> {
    return (point as HlcAreaPoint).close === undefined;
  }

  defaultOptions(): HlcAreaOptions {
    return {
      ...customSeriesDefaultOptions,
      highLineColor: "",
      lowLineColor: "",
      closeLineColor: "",
      areaTopColor: "",
      areaBottomColor: "",
      lineWidth: 2,
    };
  }

  private draw(target: CanvasRenderingTarget2D, toY: PriceToCoordinateConverter): void {
    const data = this.data, options = this.options;
    if (!data?.visibleRange || !options || !data.bars.length) return;
    const visFrom = data.visibleRange.from, visTo = data.visibleRange.to;
    if (visTo <= visFrom) return;
    const from = Math.max(0, visFrom - 1);
    const to = Math.min(data.bars.length, visTo + 1);
    if (to <= from) return;

    type Plotted = { x: number; high: number; low: number; close: number };
    const runs: Plotted[][] = [];
    let current: Plotted[] = [];
    for (let index = from; index < to; index++) {
      const bar = data.bars[index];
      const item = bar.originalData;
      const high = item?.high !== undefined ? toY(item.high) : null;
      const low = item?.low !== undefined ? toY(item.low) : null;
      const close = item?.close !== undefined ? toY(item.close) : null;
      if (high === null || low === null || close === null) {
        if (current.length) { runs.push(current); current = []; }
        continue;
      }
      // Never read uncomputed/stale bar.x outside visibleRange; derive boundary x from adjacent visible bar.
      const x = index < visFrom
        ? data.bars[visFrom].x - (visFrom - index) * data.barSpacing
        : index >= visTo
          ? data.bars[visTo - 1].x + (index - (visTo - 1)) * data.barSpacing
          : bar.x;
      current.push({ x, high, low, close });
    }
    if (current.length) runs.push(current);
    if (!runs.length) return;

    target.useBitmapCoordinateSpace(({ context, horizontalPixelRatio: hr, verticalPixelRatio: vr }) => {
      const stroke = Math.max(1, Math.round(options.lineWidth * hr));
      context.lineJoin = "round";
      context.lineCap = "round";

      for (const run of runs) {
        if (run.length >= 2) {
          // Upper band: High to Close
          context.fillStyle = options.areaTopColor;
          context.beginPath();
          context.moveTo(run[0].x * hr, run[0].high * vr);
          for (let i = 1; i < run.length; i++) context.lineTo(run[i].x * hr, run[i].high * vr);
          for (let i = run.length - 1; i >= 0; i--) context.lineTo(run[i].x * hr, run[i].close * vr);
          context.closePath();
          context.fill();

          // Lower band: Close to Low
          context.fillStyle = options.areaBottomColor;
          context.beginPath();
          context.moveTo(run[0].x * hr, run[0].close * vr);
          for (let i = 1; i < run.length; i++) context.lineTo(run[i].x * hr, run[i].close * vr);
          for (let i = run.length - 1; i >= 0; i--) context.lineTo(run[i].x * hr, run[i].low * vr);
          context.closePath();
          context.fill();
        }

        const drawLine = (key: "high" | "low" | "close", color: string, width: number) => {
          context.strokeStyle = color;
          context.lineWidth = width;
          context.beginPath();
          if (run.length === 1) {
            const half = Math.max(2, data.barSpacing * 0.35) * hr;
            context.moveTo(run[0].x * hr - half, run[0][key] * vr);
            context.lineTo(run[0].x * hr + half, run[0][key] * vr);
          } else {
            context.moveTo(run[0].x * hr, run[0][key] * vr);
            for (let i = 1; i < run.length; i++) context.lineTo(run[i].x * hr, run[i][key] * vr);
          }
          context.stroke();
        };

        drawLine("high", options.highLineColor, Math.max(1, Math.round(stroke * 0.75)));
        drawLine("low", options.lowLineColor, Math.max(1, Math.round(stroke * 0.75)));
        drawLine("close", options.closeLineColor, stroke);
      }
    });
  }
}
