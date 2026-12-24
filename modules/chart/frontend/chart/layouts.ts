/* Multi-chart layouts, 1 to 8 charts, each drawn as a CSS grid (TradingView's layout menu, its arrangements per count). */

export interface Arrangement {
  id: string;
  count: number;
  cols: number;
  rowsCount: number;
  columns: string;
  rows: string;
  areas: string[];
}

export const MIN_GRID_COL_PX = 120;
export const MIN_GRID_ROW_PX = 100;
export const GRID_GAP_PX = 1;

const grid = (id: string, count: number, cols: number, rowsCount: number, areas?: string[]): Arrangement => ({
  id,
  count,
  cols,
  rowsCount,
  columns: `repeat(${cols}, minmax(0, 1fr))`,
  rows: `repeat(${rowsCount}, minmax(0, 1fr))`,
  areas: areas ?? Array.from({ length: count }, (_, index) => `${Math.floor(index / cols) + 1} / ${(index % cols) + 1}`),
});

export const ARRANGEMENTS: Arrangement[] = [
  grid("1", 1, 1, 1),
  grid("2h", 2, 2, 1), grid("2v", 2, 1, 2),
  grid("3h", 3, 3, 1), grid("3v", 3, 1, 3),
  grid("3l", 3, 2, 2, ["1 / 1 / 3 / 2", "1 / 2", "2 / 2"]), grid("3r", 3, 2, 2, ["1 / 1", "2 / 1", "1 / 2 / 3 / 3"]),
  grid("3t", 3, 2, 2, ["1 / 1 / 2 / 3", "2 / 1", "2 / 2"]), grid("3b", 3, 2, 2, ["1 / 1", "1 / 2", "2 / 1 / 3 / 3"]),
  grid("4", 4, 2, 2), grid("4h", 4, 4, 1), grid("4v", 4, 1, 4),
  grid("4l", 4, 2, 3, ["1 / 1 / 4 / 2", "1 / 2", "2 / 2", "3 / 2"]), grid("4t", 4, 3, 2, ["1 / 1 / 2 / 4", "2 / 1", "2 / 2", "2 / 3"]),
  grid("5", 5, 3, 2, ["1 / 1 / 2 / 2", "1 / 2 / 2 / 4", "2 / 1", "2 / 2", "2 / 3"]), grid("5h", 5, 5, 1),
  grid("5l", 5, 2, 4, ["1 / 1 / 5 / 2", "1 / 2", "2 / 2", "3 / 2", "4 / 2"]),
  grid("6", 6, 3, 2), grid("6v", 6, 2, 3), grid("6h", 6, 6, 1),
  grid("7", 7, 4, 2, ["1 / 1 / 3 / 2", "1 / 2", "1 / 3", "1 / 4", "2 / 2", "2 / 3", "2 / 4"]),
  grid("8", 8, 4, 2), grid("8v", 8, 2, 4),
];

export const arrangement = (id: string): Arrangement => ARRANGEMENTS.find(item => item.id === id)!;

/** Validate persisted track weights for a given track count; returns undefined when missing or invalid. */
export function validTrackWeights(weights: unknown, count: number): number[] | undefined {
  if (count <= 1 || !Array.isArray(weights) || weights.length !== count) return undefined;
  const cleaned = weights.map(value => Number(value));
  if (cleaned.some(value => !Number.isFinite(value) || value <= 0)) return undefined;
  return cleaned;
}

/** Return `count` positive weights, defaulting to equal `1`s when `weights` is absent or invalid. */
export function normalizeWeights(weights: readonly number[] | undefined, count: number): number[] {
  const valid = validTrackWeights(weights, count);
  if (!valid) return Array.from({ length: Math.max(1, count) }, () => 1);
  const total = valid.reduce((sum, value) => sum + value, 0);
  if (!(total > 0)) return Array.from({ length: count }, () => 1);
  return valid.map(value => (value / total) * count);
}

/** CSS `grid-template-columns` / `grid-template-rows` value for `count` tracks with optional weights. */
export function gridTemplateForWeights(count: number, weights?: readonly number[]): string {
  const valid = validTrackWeights(weights, count);
  if (!valid) return `repeat(${count}, minmax(0, 1fr))`;
  return valid.map(weight => `minmax(0, ${weight}fr)`).join(" ");
}

/** Cumulative fraction (0..1) of each internal divider `0..count-2`. */
export function dividerOffsetsFraction(weights: readonly number[]): number[] {
  if (weights.length <= 1) return [];
  const total = weights.reduce((sum, value) => sum + value, 0);
  if (!(total > 0)) return Array.from({ length: weights.length - 1 }, (_, i) => (i + 1) / weights.length);
  const result: number[] = [];
  let acc = 0;
  for (let index = 0; index < weights.length - 1; index++) {
    acc += weights[index];
    result.push(acc / total);
  }
  return result;
}

/** Exact CSS `left` / `top` coordinate centered on the `index`-th 1px hairline gap between tracks. */
export function dividerPositionCss(index: number, fraction: number, count: number, gapPx = GRID_GAP_PX): string {
  const totalGap = Math.max(0, count - 1) * gapPx;
  const gapCenter = index * gapPx + gapPx / 2;
  return `calc((100% - ${totalGap}px) * ${fraction} + ${gapCenter}px)`;
}

export interface DividerSegment {
  axis: "col" | "row";
  trackIndex: number;
  /** Inclusive start track index along the orthogonal axis (`0..orthCount-1`). */
  spanStart: number;
  /** Exclusive end track index along the orthogonal axis (`1..orthCount`). */
  spanEnd: number;
}

/** Parse a CSS `grid-area` string (`r1 / c1` or `r1 / c1 / r2 / c2`, 1-based) into 0-based half-open bounds. */
export function parseGridArea(area: string): { rowStart: number; colStart: number; rowEnd: number; colEnd: number } {
  const parts = area.split("/").map(part => Number.parseInt(part.trim(), 10));
  const rowStart = Math.max(0, (parts[0] || 1) - 1);
  const colStart = Math.max(0, (parts[1] || 1) - 1);
  const rowEnd = parts.length >= 3 && Number.isFinite(parts[2]) ? Math.max(rowStart + 1, parts[2] - 1) : rowStart + 1;
  const colEnd = parts.length >= 4 && Number.isFinite(parts[3]) ? Math.max(colStart + 1, parts[3] - 1) : colStart + 1;
  return { rowStart, colStart, rowEnd, colEnd };
}

/** Compute exact non-overlapping divider segments for `shape` so resizers only appear on true seams between
    adjacent cells and never cut across the interior of a cell that spans multiple rows or columns. */
export function dividerSegments(shape: Arrangement): DividerSegment[] {
  const { cols, rowsCount, areas } = shape;
  if (cols <= 1 && rowsCount <= 1) return [];
  const owner: number[][] = Array.from({ length: rowsCount }, () => Array.from({ length: cols }, () => -1));
  areas.forEach((area, chartIdx) => {
    const { rowStart, colStart, rowEnd, colEnd } = parseGridArea(area);
    for (let r = rowStart; r < Math.min(rowsCount, rowEnd); r++) {
      for (let c = colStart; c < Math.min(cols, colEnd); c++) {
        owner[r][c] = chartIdx;
      }
    }
  });
  const segments: DividerSegment[] = [];
  for (let c = 0; c < cols - 1; c++) {
    let runStart = -1;
    for (let r = 0; r <= rowsCount; r++) {
      const seam = r < rowsCount && owner[r][c] !== owner[r][c + 1];
      if (seam && runStart < 0) runStart = r;
      else if (!seam && runStart >= 0) {
        segments.push({ axis: "col", trackIndex: c, spanStart: runStart, spanEnd: r });
        runStart = -1;
      }
    }
  }
  for (let r = 0; r < rowsCount - 1; r++) {
    let runStart = -1;
    for (let c = 0; c <= cols; c++) {
      const seam = c < cols && owner[r][c] !== owner[r + 1][c];
      if (seam && runStart < 0) runStart = c;
      else if (!seam && runStart >= 0) {
        segments.push({ axis: "row", trackIndex: r, spanStart: runStart, spanEnd: c });
        runStart = -1;
      }
    }
  }
  return segments;
}

/** Exact CSS start/end insets (`top`/`bottom` for a col divider, `left`/`right` for a row divider) for a segment
    spanning orthogonal tracks `[spanStart, spanEnd)` with track weights `orthWeights`. */
export function trackSpanInsetsCss(
  spanStart: number,
  spanEnd: number,
  orthWeights: readonly number[],
  gapPx = GRID_GAP_PX,
): { start: string; end: string } {
  const count = orthWeights.length;
  if (count <= 1) return { start: "0px", end: "0px" };
  const total = orthWeights.reduce((sum, value) => sum + value, 0);
  const cumFraction = (upTo: number): number => {
    if (upTo <= 0) return 0;
    if (upTo >= count) return 1;
    if (!(total > 0)) return upTo / count;
    let acc = 0;
    for (let i = 0; i < upTo; i++) acc += orthWeights[i];
    return acc / total;
  };
  const totalGap = Math.max(0, count - 1) * gapPx;
  const start = spanStart <= 0
    ? "0px"
    : `calc((100% - ${totalGap}px) * ${cumFraction(spanStart)} + ${(spanStart - 1) * gapPx + gapPx / 2}px)`;
  const end = spanEnd >= count
    ? "0px"
    : `calc((100% - ${totalGap}px) * ${1 - cumFraction(spanEnd)} + ${(count - spanEnd - 1) * gapPx + gapPx / 2}px)`;
  return { start, end };
}

export interface ResizeTrackInput {
  weights: readonly number[];
  trackIndex: number;
  deltaPx: number;
  containerSizePx: number;
  gapPx?: number;
  minCellPx: number;
}

/** Recompute normalized track weights when dragging the divider between `trackIndex` and `trackIndex + 1`,
    clamping both adjacent cells to at least `minCellPx` (or half their combined space on narrow viewports). */
export function computeResizedWeights({
  weights,
  trackIndex,
  deltaPx,
  containerSizePx,
  gapPx = GRID_GAP_PX,
  minCellPx,
}: ResizeTrackInput): number[] {
  const count = weights.length;
  const base = normalizeWeights(weights, count);
  if (count <= 1 || trackIndex < 0 || trackIndex >= count - 1) return base;
  const availablePx = Math.max(1, containerSizePx - Math.max(0, count - 1) * gapPx);
  const total = base.reduce((sum, value) => sum + value, 0);
  const sizes = base.map(weight => (weight / total) * availablePx);
  const pairPx = sizes[trackIndex] + sizes[trackIndex + 1];
  const effectiveMin = Math.min(Math.max(1, minCellPx), pairPx / 2);
  const nextFirst = Math.max(effectiveMin, Math.min(pairPx - effectiveMin, sizes[trackIndex] + deltaPx));
  const nextSecond = pairPx - nextFirst;
  sizes[trackIndex] = nextFirst;
  sizes[trackIndex + 1] = nextSecond;
  return sizes.map(px => Math.max(0.01, Number(((px / availablePx) * count).toFixed(4))));
}
