/* Realized Liquidations price-level profile canvas primitive on Lightweight Charts (ISeriesPrimitive on main price pane). */
import type {
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesAttachedParameter,
  SeriesType,
} from "lightweight-charts";
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import type { RealizedLiquidationRow } from "../wire";
import { chartColors, withAlpha } from "./theme";

export const DEFAULT_PROFILE_WIDTH_RATIO = 0.22;
export const MAX_PROFILE_WIDTH_PX = 200;

/** Resolve default realized-liquidation bar colors from live theme tokens (respecting global up/down polarity). */
export function defaultRealizedLiqColors(): { longColor: string; shortColor: string } {
  const colors = chartColors();
  return {
    longColor: withAlpha(colors.down, 0.7),
    shortColor: withAlpha(colors.up, 0.7),
  };
}

export interface RealizedProfileRect {
  x: number;
  y: number;
  width: number;
  height: number;
  side: "long" | "short";
}

export interface RealizedProfileLayoutOptions {
  mediaWidth: number;
  mediaHeight: number;
  dock: "left" | "right";
  widthRatio?: number;
  priceToY: (price: number) => number | null;
}

/** Pure geometry builder for realized liquidation horizontal price bars docked left or right. */
export function computeRealizedProfileBars(
  rows: readonly RealizedLiquidationRow[],
  options: RealizedProfileLayoutOptions,
): RealizedProfileRect[] {
  const { mediaWidth, mediaHeight, dock, priceToY } = options;
  if (!rows.length || mediaWidth <= 0 || mediaHeight <= 0) return [];
  let maxTotal = 0;
  for (const row of rows) {
    const total = Math.max(0, row.longUsd) + Math.max(0, row.shortUsd);
    if (Number.isFinite(total) && total > maxTotal) maxTotal = total;
  }
  if (maxTotal <= 0) return [];

  const ratio = options.widthRatio ?? DEFAULT_PROFILE_WIDTH_RATIO;
  const maxWidth = Math.min(MAX_PROFILE_WIDTH_PX, Math.max(24, mediaWidth * ratio));
  const rects: RealizedProfileRect[] = [];

  for (const row of rows) {
    const longUsd = Math.max(0, Number.isFinite(row.longUsd) ? row.longUsd : 0);
    const shortUsd = Math.max(0, Number.isFinite(row.shortUsd) ? row.shortUsd : 0);
    const total = longUsd + shortUsd;
    if (total <= 0) continue;

    const yHigh = priceToY(row.priceHigh);
    const yLow = priceToY(row.priceLow);
    const yMid = priceToY(row.priceMid);
    let top: number;
    let height: number;
    if (yHigh !== null && yLow !== null) {
      top = Math.min(yHigh, yLow);
      height = Math.max(1.5, Math.abs(yLow - yHigh) - 0.5);
    } else if (yMid !== null) {
      height = 3;
      top = yMid - height * 0.5;
    } else {
      continue;
    }
    if (top + height < 0 || top > mediaHeight) continue;

    const totalW = Math.max(1, (total / maxTotal) * maxWidth);
    const longW = (longUsd / total) * totalW;
    const shortW = (shortUsd / total) * totalW;

    if (dock === "left") {
      if (longW > 0.25) {
        rects.push({ x: 0, y: top, width: longW, height, side: "long" });
      }
      if (shortW > 0.25) {
        rects.push({ x: longW, y: top, width: shortW, height, side: "short" });
      }
    } else {
      const startX = mediaWidth - totalW;
      if (shortW > 0.25) {
        rects.push({ x: startX, y: top, width: shortW, height, side: "short" });
      }
      if (longW > 0.25) {
        rects.push({ x: startX + shortW, y: top, width: longW, height, side: "long" });
      }
    }
  }
  return rects;
}

export class RealizedLiquidationsPrimitive implements ISeriesPrimitive<number> {
  private series: ISeriesApi<SeriesType, number> | null = null;
  private request: () => void = () => undefined;
  private rows: readonly RealizedLiquidationRow[] = [];
  private dock: "left" | "right" = "left";
  private longColor: string | null = null;
  private shortColor: string | null = null;
  private readonly view: IPrimitivePaneView;

  constructor(options?: {
    rows?: readonly RealizedLiquidationRow[];
    dock?: "left" | "right";
    longColor?: string | null;
    shortColor?: string | null;
  }) {
    if (options?.rows) this.rows = options.rows;
    if (options?.dock) this.dock = options.dock;
    if (options?.longColor !== undefined) this.longColor = options.longColor ?? null;
    if (options?.shortColor !== undefined) this.shortColor = options.shortColor ?? null;
    this.view = {
      zOrder: () => "bottom",
      renderer: (): IPrimitivePaneRenderer => ({
        draw: (target: CanvasRenderingTarget2D) => this.draw(target),
      }),
    };
  }

  attached(param: SeriesAttachedParameter<number>): void {
    this.series = param.series as ISeriesApi<SeriesType, number>;
    this.request = param.requestUpdate;
  }

  detached(): void {
    this.series = null;
  }

  updateAllViews(): void {}
  paneViews(): readonly IPrimitivePaneView[] { return [this.view]; }

  /** Resolve effective canvas fill colors (explicit override or live theme up/down polarity tokens). */
  resolvedColors(): { longColor: string; shortColor: string } {
    if (this.longColor && this.shortColor) {
      return { longColor: this.longColor, shortColor: this.shortColor };
    }
    const defaults = defaultRealizedLiqColors();
    return {
      longColor: this.longColor ?? defaults.longColor,
      shortColor: this.shortColor ?? defaults.shortColor,
    };
  }

  update(options: {
    rows: readonly RealizedLiquidationRow[];
    dock?: "left" | "right";
    longColor?: string | null;
    shortColor?: string | null;
  }): void {
    this.rows = options.rows;
    if (options.dock) this.dock = options.dock;
    if ("longColor" in options) this.longColor = options.longColor ?? null;
    if ("shortColor" in options) this.shortColor = options.shortColor ?? null;
    this.request();
  }

  private draw(target: CanvasRenderingTarget2D): void {
    if (!this.series || !this.rows.length) return;
    const series = this.series;
    const { longColor, shortColor } = this.resolvedColors();
    target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
      const rects = computeRealizedProfileBars(this.rows, {
        mediaWidth: mediaSize.width,
        mediaHeight: mediaSize.height,
        dock: this.dock,
        priceToY: price => series.priceToCoordinate(price),
      });
      if (!rects.length) return;
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, 0, mediaSize.width, mediaSize.height);
      ctx.clip();
      for (const rect of rects) {
        ctx.fillStyle = rect.side === "long" ? longColor : shortColor;
        ctx.fillRect(rect.x, rect.y, rect.width, rect.height);
      }
      ctx.restore();
    });
  }
}
