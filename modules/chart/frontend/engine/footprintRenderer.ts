/* Canvas 2D rendering helpers for the Volume Footprint series primitive. */
import type { CanvasRenderingTarget2D } from "fancy-canvas";
import { withAlpha, type ChartColors } from "./theme";
import {
  computeBidAskCellAlpha,
  computeDeltaCellAlpha,
  computeLevelMetrics,
  computeRowGeometry,
  fmtFootprintCellQty,
  isDarkHex,
  resolveBarStep,
  resolveFootprintCandleRange,
  type AggregatedFootprint,
  type FootprintBarData,
  type FootprintColumnLayout,
  type FootprintLevelData,
  type FootprintOhlcBar,
  type FootprintRowGeometry,
  type ResolvedFootprintSettings,
  type SkeletonOhlcBar,
  type VisibleFootprintBar,
} from "./footprintLayout";

export type PriceToY = (price: number) => number | null;

interface FootprintPaintPalette {
  colors: ChartColors;
  dark: boolean;
  pocBlockFill: string;
  pocStrokeColor: string;
  cellBackdrop: string;
}

interface BarColumnEdges {
  x: number;
  spineLeft: number;
  spineRight: number;
  leftEdge: number;
  rightEdge: number;
  halfW: number;
  clusterW: number;
}

function paintCandleBar(
  ctx: CanvasRenderingContext2D,
  priceToY: PriceToY,
  ohlc: FootprintOhlcBar,
  x: number,
  bodyW: number,
  minBodyH: number,
  spacing: number,
  mediaWidth: number,
  colors: ChartColors,
): void {
  if (x + spacing < 0 || x - spacing > mediaWidth) return;
  const yHigh = priceToY(ohlc.high);
  const yLow = priceToY(ohlc.low);
  const yOpen = priceToY(ohlc.open);
  const yClose = priceToY(ohlc.close);
  if (yHigh === null || yLow === null || yOpen === null || yClose === null) return;
  const up = ohlc.close >= ohlc.open;
  const wickX = Math.round(x) + 0.5;
  ctx.strokeStyle = up ? colors.wickUp : colors.wickDown;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(wickX, yHigh);
  ctx.lineTo(wickX, yLow);
  ctx.stroke();
  const top = Math.min(yOpen, yClose);
  const h = Math.max(minBodyH, Math.abs(yClose - yOpen));
  ctx.fillStyle = up ? colors.up : colors.down;
  ctx.fillRect(x - bodyW / 2, top, bodyW, h);
}

/** Paint standard candlesticks directly on Canvas when zoomed out below MIN_FOOTPRINT_SPACING. */
export function drawZoomedOutCandles(
  target: CanvasRenderingTarget2D,
  skeletonOhlcBars: readonly SkeletonOhlcBar[],
  visibleTradeBars: readonly VisibleFootprintBar[],
  spacing: number,
  priceToY: PriceToY,
  colors: ChartColors,
): void {
  const bodyW = Math.max(1, Math.min(spacing - 1, Math.floor(spacing * 0.78)));
  target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, mediaSize.width, mediaSize.height);
    ctx.clip();
    for (const item of skeletonOhlcBars) {
      paintCandleBar(ctx, priceToY, item.ohlc, item.x, bodyW, 1, spacing, mediaSize.width, colors);
    }
    for (const item of visibleTradeBars) {
      paintCandleBar(ctx, priceToY, item.ohlc ?? item.bar, item.x, bodyW, 1, spacing, mediaSize.width, colors);
    }
    ctx.restore();
  });
}

function drawPocOutline(
  ctx: CanvasRenderingContext2D,
  edges: BarColumnEdges,
  row: FootprintRowGeometry,
  pocStrokeColor: string,
): void {
  ctx.strokeStyle = pocStrokeColor;
  ctx.lineWidth = 1.5;
  ctx.strokeRect(
    edges.leftEdge + 0.75,
    row.top + 0.75,
    Math.max(2, edges.clusterW - 1.5),
    Math.max(2, row.cellH - 1.5),
  );
}

function drawBidAskRow(
  ctx: CanvasRenderingContext2D,
  lvl: FootprintLevelData,
  edges: BarColumnEdges,
  row: FootprintRowGeometry,
  maxSide: number,
  inVA: boolean,
  isPoc: boolean,
  showBidAskNumbers: boolean,
  palette: FootprintPaintPalette,
): boolean {
  const { colors, pocBlockFill, pocStrokeColor, cellBackdrop } = palette;
  const detailed = showBidAskNumbers && row.rowDetailed;

  if (!detailed && isPoc) {
    ctx.fillStyle = pocBlockFill;
    ctx.fillRect(edges.leftEdge, row.top, edges.halfW, row.cellH);
    ctx.fillRect(edges.spineRight, row.top, edges.halfW, row.cellH);
    if (lvl.sellVolume > 0 && edges.halfW >= 4) {
      ctx.fillStyle = withAlpha(colors.down, 0.72);
      ctx.fillRect(edges.leftEdge, row.top, 1, row.cellH);
    }
    if (lvl.buyVolume > 0 && edges.halfW >= 4) {
      ctx.fillStyle = withAlpha(colors.up, 0.72);
      ctx.fillRect(edges.rightEdge - 1, row.top, 1, row.cellH);
    }
    return false;
  }

  if (detailed) {
    ctx.fillStyle = cellBackdrop;
    ctx.fillRect(edges.leftEdge, row.top, edges.clusterW, row.cellH);
  }
  const sellAlpha = computeBidAskCellAlpha(lvl.sellVolume, maxSide, inVA, detailed, lvl.sellImbalance);
  const buyAlpha = computeBidAskCellAlpha(lvl.buyVolume, maxSide, inVA, detailed, lvl.buyImbalance);
  ctx.fillStyle = withAlpha(colors.down, sellAlpha);
  ctx.fillRect(edges.leftEdge, row.top, edges.halfW, row.cellH);
  ctx.fillStyle = withAlpha(colors.up, buyAlpha);
  ctx.fillRect(edges.spineRight, row.top, edges.halfW, row.cellH);

  if (detailed) {
    const fontPx = Math.max(9.5, Math.min(11, Math.floor(row.cellH * 0.64)));
    const maxTextW = Math.max(10, edges.halfW - 5);
    ctx.font = `${lvl.sellImbalance ? 700 : 500} ${fontPx}px ${colors.font}`;
    ctx.textAlign = "right";
    ctx.fillStyle = lvl.sellImbalance ? colors.textStrong : (inVA ? colors.textStrong : colors.text);
    ctx.fillText(fmtFootprintCellQty(lvl.sellVolume, maxSide), edges.spineLeft - 3, row.midY, maxTextW);

    ctx.font = `${lvl.buyImbalance ? 700 : 500} ${fontPx}px ${colors.font}`;
    ctx.textAlign = "left";
    ctx.fillStyle = lvl.buyImbalance ? colors.textStrong : (inVA ? colors.textStrong : colors.text);
    ctx.fillText(fmtFootprintCellQty(lvl.buyVolume, maxSide), edges.spineRight + 3, row.midY, maxTextW);

    if (isPoc) drawPocOutline(ctx, edges, row, pocStrokeColor);
  }
  return detailed;
}

function drawDeltaRow(
  ctx: CanvasRenderingContext2D,
  lvl: FootprintLevelData,
  edges: BarColumnEdges,
  row: FootprintRowGeometry,
  maxAbsDelta: number,
  inVA: boolean,
  isPoc: boolean,
  showDeltaNumbers: boolean,
  palette: FootprintPaintPalette,
): boolean {
  const { colors, pocBlockFill, pocStrokeColor, cellBackdrop } = palette;
  const detailed = showDeltaNumbers && row.rowDetailed;

  if (!detailed && isPoc) {
    ctx.fillStyle = pocBlockFill;
    ctx.fillRect(edges.leftEdge, row.top, edges.clusterW, row.cellH);
    return false;
  }

  if (detailed) {
    ctx.fillStyle = cellBackdrop;
    ctx.fillRect(edges.leftEdge, row.top, edges.clusterW, row.cellH);
  }
  const alpha = computeDeltaCellAlpha(lvl.delta, maxAbsDelta, inVA, detailed);
  ctx.fillStyle = withAlpha(lvl.delta >= 0 ? colors.up : colors.down, alpha);
  ctx.fillRect(edges.leftEdge, row.top, edges.clusterW, row.cellH);

  if (detailed) {
    const fontPx = Math.max(9.5, Math.min(11, Math.floor(row.cellH * 0.64)));
    ctx.font = `500 ${fontPx}px ${colors.font}`;
    ctx.textAlign = "center";
    ctx.fillStyle = inVA ? colors.textStrong : colors.text;
    const prefix = lvl.delta > 0 ? "+" : "";
    ctx.fillText(`${prefix}${fmtFootprintCellQty(lvl.delta, maxAbsDelta)}`, edges.x, row.midY, Math.max(12, edges.clusterW - 4));
    if (isPoc) drawPocOutline(ctx, edges, row, pocStrokeColor);
  }
  return detailed;
}

function drawProfileRow(
  ctx: CanvasRenderingContext2D,
  lvl: FootprintLevelData,
  edges: BarColumnEdges,
  row: FootprintRowGeometry,
  maxTotal: number,
  maxAbsDelta: number,
  inVA: boolean,
  isPoc: boolean,
  cluster: ResolvedFootprintSettings["cluster"],
  palette: FootprintPaintPalette,
): void {
  const { colors, pocBlockFill } = palette;
  if (cluster === "profile") {
    const wTotal = Math.max(2, (lvl.totalVolume / maxTotal) * edges.clusterW);
    const wSell = lvl.totalVolume > 0 ? (lvl.sellVolume / lvl.totalVolume) * wTotal : 0;
    const wBuy = lvl.totalVolume > 0 ? (lvl.buyVolume / lvl.totalVolume) * wTotal : 0;
    const wNeutral = Math.max(0, wTotal - wSell - wBuy);
    if (isPoc) {
      ctx.fillStyle = pocBlockFill;
      ctx.fillRect(edges.leftEdge, row.top, wTotal, row.cellH);
    } else {
      const alpha = inVA ? 0.72 : 0.26;
      if (wSell > 0) {
        ctx.fillStyle = withAlpha(colors.down, alpha);
        ctx.fillRect(edges.leftEdge, row.top, wSell, row.cellH);
      }
      if (wBuy > 0) {
        ctx.fillStyle = withAlpha(colors.up, alpha);
        ctx.fillRect(edges.leftEdge + wSell, row.top, wBuy, row.cellH);
      }
      if (wNeutral > 0.01) {
        ctx.fillStyle = withAlpha(colors.text, alpha * 0.45);
        ctx.fillRect(edges.leftEdge + wSell + wBuy, row.top, wNeutral, row.cellH);
      }
    }
    return;
  }

  const w = Math.max(2, (Math.abs(lvl.delta) / maxAbsDelta) * edges.halfW);
  if (isPoc) {
    ctx.fillStyle = pocBlockFill;
    ctx.fillRect(lvl.delta >= 0 ? edges.spineRight : edges.spineLeft - w, row.top, w, row.cellH);
    return;
  }
  const alpha = inVA ? 0.76 : 0.28;
  if (lvl.delta >= 0) {
    ctx.fillStyle = withAlpha(colors.up, alpha);
    ctx.fillRect(edges.spineRight, row.top, w, row.cellH);
  } else {
    ctx.fillStyle = withAlpha(colors.down, alpha);
    ctx.fillRect(edges.spineLeft - w, row.top, w, row.cellH);
  }
}

function drawCenterSpine(
  ctx: CanvasRenderingContext2D,
  priceToY: PriceToY,
  candle: { open: number; high: number; low: number; close: number },
  x: number,
  candleW: number,
  cluster: ResolvedFootprintSettings["cluster"],
  clusterTopY: number,
  clusterBotY: number,
  drewNumbers: boolean,
  mediaHeight: number,
  colors: ChartColors,
): void {
  if (candleW > 0) {
    const yHigh = priceToY(candle.high);
    const yLow = priceToY(candle.low);
    const yOpen = priceToY(candle.open);
    const yClose = priceToY(candle.close);
    if (yHigh === null || yLow === null || yOpen === null || yClose === null) return;
    const up = candle.close >= candle.open;
    const wickX = Math.round(x) + 0.5;
    ctx.strokeStyle = up ? colors.wickUp : colors.wickDown;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(wickX, yHigh);
    ctx.lineTo(wickX, yLow);
    ctx.stroke();

    const bodyTop = Math.min(yOpen, yClose);
    const bodyH = Math.max(2, Math.abs(yClose - yOpen));
    ctx.fillStyle = up ? colors.up : colors.down;
    ctx.fillRect(x - candleW / 2, bodyTop, candleW, bodyH);
  } else if (
    (cluster === "bidAsk" || cluster === "deltaProfile")
    && Number.isFinite(clusterTopY)
    && clusterBotY > clusterTopY
  ) {
    const midX = Math.round(x) + 0.5;
    ctx.strokeStyle = withAlpha(colors.text, drewNumbers ? 0.22 : 0.16);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(midX, Math.max(0, clusterTopY));
    ctx.lineTo(midX, Math.min(mediaHeight, clusterBotY));
    ctx.stroke();
  }
}

function drawStackedImbalances(
  ctx: CanvasRenderingContext2D,
  priceToY: PriceToY,
  agg: AggregatedFootprint,
  edges: BarColumnEdges,
  imbalanceBarW: number,
  minRun: number,
  colors: ChartColors,
): void {
  const step = agg.step;
  for (const run of agg.buyImbalanceRuns) {
    if (run.count < minRun) continue;
    const y1 = priceToY(run.toPrice + step);
    const y2 = priceToY(run.fromPrice);
    if (y1 === null || y2 === null) continue;
    ctx.fillStyle = withAlpha(colors.up, 0.92);
    ctx.fillRect(edges.rightEdge - imbalanceBarW, Math.min(y1, y2), imbalanceBarW, Math.max(3, Math.abs(y2 - y1)));
  }
  for (const run of agg.sellImbalanceRuns) {
    if (run.count < minRun) continue;
    const y1 = priceToY(run.toPrice + step);
    const y2 = priceToY(run.fromPrice);
    if (y1 === null || y2 === null) continue;
    ctx.fillStyle = withAlpha(colors.down, 0.92);
    ctx.fillRect(edges.leftEdge, Math.min(y1, y2), imbalanceBarW, Math.max(3, Math.abs(y2 - y1)));
  }
}

function drawSummaryFooter(
  ctx: CanvasRenderingContext2D,
  bar: FootprintBarData,
  edges: BarColumnEdges,
  clusterBotY: number,
  maxSide: number,
  mediaHeight: number,
  palette: FootprintPaintPalette,
): void {
  const baseY = clusterBotY + 8;
  if (baseY >= mediaHeight - 6) return;
  const { colors, dark } = palette;
  const maxFooterW = Math.max(20, edges.clusterW);
  const hasVolRow = baseY + 11 < mediaHeight - 4;
  const plateH = hasVolRow ? 22 : 12;
  const plateW = Math.min(edges.clusterW, Math.max(26, maxFooterW));
  ctx.fillStyle = withAlpha(colors.background, dark ? 0.78 : 0.84);
  ctx.fillRect(edges.x - plateW / 2, baseY - 6, plateW, plateH);
  const dSign = bar.delta > 0 ? "+" : "";
  ctx.font = `600 9.5px ${colors.font}`;
  ctx.textAlign = "center";
  ctx.fillStyle = bar.delta >= 0 ? colors.up : colors.down;
  ctx.fillText(`${dSign}${fmtFootprintCellQty(bar.delta, Math.max(bar.volume, maxSide))}`, edges.x, baseY, maxFooterW);
  if (hasVolRow) {
    ctx.font = `500 9px ${colors.font}`;
    ctx.fillStyle = withAlpha(colors.text, 0.78);
    ctx.fillText(fmtFootprintCellQty(bar.volume, bar.volume), edges.x, baseY + 11, maxFooterW);
  }
}

export interface FootprintSceneParams {
  skeletonOhlcBars: readonly SkeletonOhlcBar[];
  visibleTradeBars: readonly VisibleFootprintBar[];
  spacing: number;
  layout: FootprintColumnLayout;
  settings: ResolvedFootprintSettings;
  colors: ChartColors;
  baseStep: number;
  effectiveStep: number;
  barSteps: ReadonlyMap<number, number>;
  priceToY: PriceToY;
  getAggregated: (bar: FootprintBarData, barStep: number, barBase: number) => AggregatedFootprint;
}

function drawFootprintBar(
  ctx: CanvasRenderingContext2D,
  item: VisibleFootprintBar,
  mediaHeight: number,
  dividerW: number,
  palette: FootprintPaintPalette,
  params: FootprintSceneParams,
): void {
  const { bar, x, ohlc } = item;
  const { layout, settings, colors, baseStep, effectiveStep, barSteps, priceToY, getAggregated } = params;
  const { candleW, clusterW, halfW, showBidAskNumbers, showDeltaNumbers, showSummaryFooter, imbalanceBarW } = layout;
  const barBase = barSteps.get(bar.time) ?? baseStep;
  const agg = getAggregated(bar, resolveBarStep(effectiveStep, barBase), barBase);
  if (!agg.levels.length) return;

  const candle = resolveFootprintCandleRange(bar, ohlc, agg.step);
  const step = agg.step;
  const edges: BarColumnEdges = {
    x,
    spineLeft: x - dividerW / 2,
    spineRight: x + dividerW / 2,
    leftEdge: x - dividerW / 2 - halfW,
    rightEdge: x + dividerW / 2 + halfW,
    halfW,
    clusterW,
  };
  const metrics = computeLevelMetrics(agg.levels);
  ctx.textBaseline = "middle";

  let clusterTopY = Infinity;
  let clusterBotY = -Infinity;
  let drewNumbers = false;

  // 1. Uniform-width heatmap cells centered symmetrically around the middle spine.
  for (const lvl of agg.levels) {
    const yTop = priceToY(lvl.price + step);
    const yBot = priceToY(lvl.price);
    if (yTop === null || yBot === null) continue;
    const row = computeRowGeometry(yTop, yBot);
    if (row.top < clusterTopY) clusterTopY = row.top;
    if (row.top + row.cellH > clusterBotY) clusterBotY = row.top + row.cellH;
    if (row.top + row.cellH < 0 || row.top > mediaHeight) continue;

    const inVA = agg.val !== null && agg.vah !== null
      && lvl.price >= agg.val - step * 0.1
      && lvl.price <= agg.vah + step * 0.1;
    const isPoc = settings.poc && agg.poc !== null && Math.abs(lvl.price - agg.poc) <= step * 0.25;

    if (settings.cluster === "bidAsk") {
      if (drawBidAskRow(ctx, lvl, edges, row, metrics.maxSide, inVA, isPoc, showBidAskNumbers, palette)) {
        drewNumbers = true;
      }
    } else if (settings.cluster === "delta") {
      if (drawDeltaRow(ctx, lvl, edges, row, metrics.maxAbsDelta, inVA, isPoc, showDeltaNumbers, palette)) {
        drewNumbers = true;
      }
    } else {
      drawProfileRow(ctx, lvl, edges, row, metrics.maxTotal, metrics.maxAbsDelta, inVA, isPoc, settings.cluster, palette);
    }
  }

  // 2. Center compact candle spine right between Bid (left) and Ask (right), or subtle 1px divider when off.
  drawCenterSpine(ctx, priceToY, candle, x, candleW, settings.cluster, clusterTopY, clusterBotY, drewNumbers, mediaHeight, colors);

  // 3. Stacked imbalance markers: 2px outer vertical bars in detailed mode.
  if (settings.stacked && settings.cluster === "bidAsk" && drewNumbers) {
    drawStackedImbalances(ctx, priceToY, agg, edges, imbalanceBarW, settings.minImbalanceRun, colors);
  }

  // 4. Per-bar Delta & Volume summary footer ONLY in detailed numbered mode, snug 8px below clusterBotY with crisp backdrop.
  if (showSummaryFooter && drewNumbers && Number.isFinite(clusterBotY)) {
    drawSummaryFooter(ctx, bar, edges, clusterBotY, metrics.maxSide, mediaHeight, palette);
  }
}

/** Paint skeleton OHLC candlesticks plus all visible footprint clusters, spines, imbalance rails, and footers. */
export function drawFootprintScene(target: CanvasRenderingTarget2D, params: FootprintSceneParams): void {
  const { skeletonOhlcBars, visibleTradeBars, spacing, layout, colors, priceToY } = params;
  const dividerW = layout.candleW > 0 ? layout.candleW : 1;
  const dark = isDarkHex(colors.background);
  const palette: FootprintPaintPalette = {
    colors,
    dark,
    pocBlockFill: withAlpha(colors.textStrong, dark ? 0.92 : 0.88),
    pocStrokeColor: dark ? withAlpha(colors.textStrong, 0.92) : colors.textStrong,
    cellBackdrop: withAlpha(colors.background, dark ? 0.56 : 0.68),
  };

  target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, mediaSize.width, mediaSize.height);
    ctx.clip();

    // 0. Unloaded or incomplete historical bars render as standard candlesticks (never mixed with LWC candles).
    const normalBodyW = Math.max(3, Math.min(spacing * 0.68, 24));
    for (const { ohlc, x } of skeletonOhlcBars) {
      paintCandleBar(ctx, priceToY, ohlc, x, normalBodyW, 1.5, spacing, mediaSize.width, colors);
    }
    for (const item of visibleTradeBars) {
      if (item.x + layout.colW < 0 || item.x - layout.colW > mediaSize.width) continue;
      drawFootprintBar(ctx, item, mediaSize.height, dividerW, palette, params);
    }
    ctx.restore();
  });
}
