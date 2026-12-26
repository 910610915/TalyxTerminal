/* Fast viewport-sliced embedded OHLCV + trade marker canvas chart backed by GET /runs/{run_id}/chart/slice.
   Loads at most ~2,000 downsampled bars & markers per viewport (200k 1m bars -> < 100ms render),
   supports smooth pan/zoom with debounced slice refetch, and uses --tx-* tokens exclusively via tokenValue. */
import { useCallback, useEffect, useRef, useState } from "react";
import { TxButton, TxIcon, tokenValue, useThemeVersion, type ModuleContext } from "@talyx/sdk";
import { timeframeMs } from "@talyx/vocab";
import { t } from "../i18n";
import { at, route } from "../types";
import { nf } from "./format";

export interface ChartSliceMarker {
  time: number;
  side: "buy" | "sell";
  price: number;
  quantity: number;
}

export interface SliceInstrument {
  instrumentId: string;
  symbol: string;
  key: string;
  sector: string;
  pnl: number;
  trades: number;
  weight?: number | null;
}

export interface ChartViewportSlice {
  runId: string;
  instrumentId: string;
  timeframe: string;
  adjustment: string;
  totalBars: number;
  returnedBars: number;
  totalMarkers: number;
  truncatedMarkers: boolean;
  window: { fromMs: number | null; toMs: number | null };
  bars: [number, number, number, number, number, number][];
  markers: ChartSliceMarker[];
  instruments?: SliceInstrument[];
}

export const SLICE_DEBOUNCE_MS = 120;
export const SLICE_MAX_BARS = 2000;
export const SLICE_MAX_MARKERS = 2000;
export const LARGE_BAR_SLICE_THRESHOLD = 50_000;

export async function fetchChartSlice(
  ctx: ModuleContext,
  opts: {
    runId: string;
    instrumentId?: string;
    cell?: number | null;
    fromMs?: number | null;
    toMs?: number | null;
    maxBars?: number;
    maxMarkers?: number;
    chartAdjustment?: string;
    signal?: AbortSignal;
  },
): Promise<ChartViewportSlice> {
  const query: Record<string, string | number> = {
    maxBars: opts.maxBars ?? SLICE_MAX_BARS,
    maxMarkers: opts.maxMarkers ?? SLICE_MAX_MARKERS,
  };
  if (opts.instrumentId) query.instrumentId = opts.instrumentId;
  if (opts.cell != null) query.cell = opts.cell;
  if (opts.fromMs != null && Number.isFinite(opts.fromMs)) query.fromMs = Math.floor(opts.fromMs);
  if (opts.toMs != null && Number.isFinite(opts.toMs)) query.toMs = Math.ceil(opts.toMs);
  if (opts.chartAdjustment) query.chartAdjustment = opts.chartAdjustment;
  return route<ChartViewportSlice>(
    ctx,
    "GET",
    at`/runs/${opts.runId}/chart/slice`,
    query,
    opts.signal ? { signal: opts.signal } : undefined,
  );
}

/** Clamp a candidate [fromMs, toMs] viewport window inside [fullFrom, fullTo] with a minimum span. */
export function clampViewportRange(
  fromMs: number,
  toMs: number,
  fullFrom: number,
  fullTo: number,
  minSpanMs = 60_000,
): [number, number] {
  const fullSpan = Math.max(minSpanMs, fullTo - fullFrom);
  const span = Math.max(minSpanMs, Math.min(fullSpan, toMs - fromMs));
  let lo = fromMs;
  let hi = lo + span;
  if (lo < fullFrom) { lo = fullFrom; hi = Math.min(fullTo, lo + span); }
  if (hi > fullTo) { hi = fullTo; lo = Math.max(fullFrom, hi - span); }
  return [Math.floor(lo), Math.ceil(hi)];
}

const VALID_TF_RE = /^[1-9]\d*(?:[smhdwy]|mo|M)$/i;

/** Minimum zoom span matching the slice's bar timeframe via @talyx/vocab (so 1s charts zoom smoothly while 1d charts don't over-zoom). */
export function sliceMinSpanMs(timeframe?: string | null): number {
  const trimmed = String(timeframe ?? "").trim();
  if (!VALID_TF_RE.test(trimmed)) return 60_000;
  const step = timeframeMs(trimmed, true) ?? 60_000;
  return Math.max(10_000, step * 10);
}

/** Compute a zoomed range around an anchor fraction (0..1) inside [fromMs, toMs]. */
export function zoomViewportRange(
  fromMs: number,
  toMs: number,
  anchorFrac: number,
  factor: number,
  fullFrom: number,
  fullTo: number,
  minSpanMs = 60_000,
): [number, number] {
  const clampedAnchor = Math.max(0, Math.min(1, anchorFrac));
  const curSpan = Math.max(1, toMs - fromMs);
  const center = fromMs + curSpan * clampedAnchor;
  const nextSpan = curSpan * factor;
  const nextFrom = center - nextSpan * clampedAnchor;
  return clampViewportRange(nextFrom, nextFrom + nextSpan, fullFrom, fullTo, minSpanMs);
}

export function formatAxisTime(ms: number, spanMs: number): string {
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  if (spanMs <= 3_600_000) {
    return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  }
  if (spanMs <= 3 * 86_400_000) {
    return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
  }
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

function formatPriceTick(price: number): string {
  const abs = Math.abs(price);
  if (abs >= 1000) return nf(price, 1);
  if (abs >= 10) return nf(price, 2);
  if (abs >= 0.1) return nf(price, 4);
  return nf(price, 5);
}

function priceBounds(bars: ChartViewportSlice["bars"], vFrom: number, vTo: number): [number, number] {
  let minP = Infinity;
  let maxP = -Infinity;
  for (let i = 0; i < bars.length; i += 1) {
    const b = bars[i];
    if (b[0] < vFrom || b[0] > vTo) continue;
    if (b[3] < minP) minP = b[3];
    if (b[2] > maxP) maxP = b[2];
  }
  if (!Number.isFinite(minP) || !Number.isFinite(maxP)) {
    for (let i = 0; i < bars.length; i += 1) {
      if (bars[i][3] < minP) minP = bars[i][3];
      if (bars[i][2] > maxP) maxP = bars[i][2];
    }
  }
  const pad = (maxP - minP || Math.abs(maxP) * 0.01 || 1) * 0.06;
  return [minP - pad, maxP + pad];
}

function drawGridAndAxes(
  g: CanvasRenderingContext2D,
  geom: { width: number; padLeft: number; padRight: number; padTop: number; plotW: number; plotH: number },
  range: { vFrom: number; spanMs: number; yMin: number; yMax: number; ySpan: number },
  colors: { grid: string; text3: string; monoFont: string },
) {
  const { width, padLeft, padRight, padTop, plotW, plotH } = geom;
  const { vFrom, spanMs, yMax, ySpan } = range;
  g.strokeStyle = colors.grid;
  g.lineWidth = 1;
  g.fillStyle = colors.text3;
  g.font = `10.5px ${colors.monoFont}`;
  g.textAlign = "left";
  g.textBaseline = "middle";
  for (let i = 0; i <= 4; i += 1) {
    const frac = i / 4;
    const py = padTop + frac * plotH;
    g.beginPath();
    g.moveTo(padLeft, Math.round(py) + 0.5);
    g.lineTo(padLeft + plotW, Math.round(py) + 0.5);
    g.stroke();
    g.fillText(formatPriceTick(yMax - frac * ySpan), padLeft + plotW + 6, py);
  }
  g.textAlign = "center";
  g.textBaseline = "top";
  const xTicks = Math.max(2, Math.min(6, Math.floor(plotW / 120)));
  for (let i = 0; i <= xTicks; i += 1) {
    const frac = i / xTicks;
    const px = padLeft + frac * plotW;
    g.fillText(formatAxisTime(vFrom + frac * spanMs, spanMs), Math.min(width - padRight - 24, Math.max(padLeft + 32, px)), padTop + plotH + 6);
  }
}

function drawSeriesAndMarkers(
  g: CanvasRenderingContext2D,
  slice: ChartViewportSlice,
  viewRange: [number, number],
  geom: { padLeft: number; padTop: number; plotW: number; plotH: number },
  yMin: number,
  ySpan: number,
  colors: { up: string; down: string; ember: string; line: string },
  focusTimeMs: number | null | undefined,
  hoverIdx: number | null,
) {
  const { padLeft, padTop, plotW, plotH } = geom;
  const [vFrom, vTo] = viewRange;
  const spanMs = Math.max(1, vTo - vFrom);
  const xOf = (ms: number) => padLeft + ((ms - vFrom) / spanMs) * plotW;
  const yOf = (price: number) => padTop + (1 - (price - yMin) / ySpan) * plotH;

  let visibleBars = 0;
  for (let i = 0; i < slice.bars.length; i += 1) {
    const ts = slice.bars[i][0];
    if (ts >= vFrom && ts <= vTo) visibleBars += 1;
  }
  const candleW = Math.max(1, Math.min(8, (plotW / Math.max(1, visibleBars || slice.bars.length)) * 0.72));
  for (const [ts, o, h, l, c] of slice.bars) {
    const px = xOf(ts);
    if (px < padLeft - candleW || px > padLeft + plotW + candleW) continue;
    const color = c >= o ? colors.up : colors.down;
    const yO = yOf(o);
    const yC = yOf(c);
    g.strokeStyle = color;
    g.beginPath();
    g.moveTo(Math.round(px) + 0.5, yOf(h));
    g.lineTo(Math.round(px) + 0.5, yOf(l));
    g.stroke();
    g.fillStyle = color;
    g.fillRect(px - candleW / 2, Math.min(yO, yC), candleW, Math.max(1, Math.abs(yC - yO)));
  }

  for (const m of slice.markers) {
    if (m.time < vFrom || m.time > vTo) continue;
    const px = xOf(m.time);
    const py = yOf(m.price);
    const isBuy = m.side === "buy";
    g.fillStyle = isBuy ? colors.up : colors.down;
    g.beginPath();
    g.moveTo(px, py + (isBuy ? -5 : 5));
    g.lineTo(px - 4.5, py + (isBuy ? 4 : -4));
    g.lineTo(px + 4.5, py + (isBuy ? 4 : -4));
    g.closePath();
    g.fill();
  }

  if (focusTimeMs != null && focusTimeMs >= vFrom && focusTimeMs <= vTo) {
    const fx = Math.round(xOf(focusTimeMs)) + 0.5;
    g.strokeStyle = colors.ember;
    g.setLineDash([3, 3]);
    g.beginPath();
    g.moveTo(fx, padTop);
    g.lineTo(fx, padTop + plotH);
    g.stroke();
    g.setLineDash([]);
  }
  if (hoverIdx != null && slice.bars[hoverIdx]) {
    const hx = xOf(slice.bars[hoverIdx][0]);
    if (hx >= padLeft && hx <= padLeft + plotW) {
      g.strokeStyle = colors.line;
      g.beginPath();
      g.moveTo(Math.round(hx) + 0.5, padTop);
      g.lineTo(Math.round(hx) + 0.5, padTop + plotH);
      g.stroke();
    }
  }
}

function paintSlicedCanvas(
  canvas: HTMLCanvasElement,
  holder: HTMLDivElement,
  slice: ChartViewportSlice,
  viewRange: [number, number],
  focusTimeMs: number | null | undefined,
  hoverIdx: number | null,
) {
  const width = holder.clientWidth;
  const height = holder.clientHeight;
  if (width <= 0 || height <= 0) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const targetW = Math.round(width * dpr);
  const targetH = Math.round(height * dpr);
  if (canvas.width !== targetW || canvas.height !== targetH) {
    canvas.width = targetW;
    canvas.height = targetH;
  }
  const g = canvas.getContext("2d");
  if (!g) return;
  g.setTransform(dpr, 0, 0, dpr, 0, 0);

  const bg = tokenValue("--tx-panel");
  const line = tokenValue("--tx-line");
  const grid = tokenValue("--tx-white-045") || line;
  const text3 = tokenValue("--tx-text-3");
  const up = tokenValue("--tx-up");
  const down = tokenValue("--tx-down");
  const ember = tokenValue("--tx-ember");
  const monoFont = tokenValue("--tx-font-mono");

  g.fillStyle = bg;
  g.fillRect(0, 0, width, height);
  if (!slice.bars.length) return;

  const padLeft = 8;
  const padRight = 64;
  const padTop = 10;
  const padBottom = 24;
  const plotW = Math.max(10, width - padLeft - padRight);
  const plotH = Math.max(10, height - padTop - padBottom);
  const [yMin, yMax] = priceBounds(slice.bars, viewRange[0], viewRange[1]);
  const ySpan = Math.max(1e-9, yMax - yMin);
  const spanMs = Math.max(1, viewRange[1] - viewRange[0]);

  drawGridAndAxes(g, { width, padLeft, padRight, padTop, plotW, plotH }, { vFrom: viewRange[0], spanMs, yMin, yMax, ySpan }, { grid, text3, monoFont });
  drawSeriesAndMarkers(g, slice, viewRange, { padLeft, padTop, plotW, plotH }, yMin, ySpan, { up, down, ember, line }, focusTimeMs, hoverIdx);
}

function fullWindowOf(slice: ChartViewportSlice): [number, number] {
  return [
    slice.window.fromMs ?? slice.bars[0]?.[0] ?? 0,
    slice.window.toMs ?? slice.bars[slice.bars.length - 1]?.[0] ?? 1,
  ];
}

function findNearestBar(bars: ChartViewportSlice["bars"], targetMs: number): number {
  let lo = 0;
  let hi = bars.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (bars[mid][0] < targetMs) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function useChartSliceViewport(
  ctx: ModuleContext,
  runId: string,
  cell: number | null | undefined,
  instrumentId: string | undefined,
  initialSlice: ChartViewportSlice,
  focusTimeMs: number | null | undefined,
) {
  const [slice, setSlice] = useState<ChartViewportSlice>(initialSlice);
  const fullWindowRef = useRef<[number, number]>(fullWindowOf(initialSlice));
  const [viewRange, setViewRange] = useState<[number, number]>(() => [...fullWindowRef.current]);
  const [fetching, setFetching] = useState(false);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setSlice(initialSlice);
    const full = fullWindowOf(initialSlice);
    fullWindowRef.current = full;
    setViewRange(full);
  }, [initialSlice]);

  const scheduleFetch = useCallback((range: [number, number]) => {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      debounceRef.current = null;
      abortRef.current?.abort();
      const ac = new AbortController();
      abortRef.current = ac;
      setFetching(true);
      void fetchChartSlice(ctx, {
        runId, instrumentId, cell, fromMs: range[0], toMs: range[1],
        maxBars: SLICE_MAX_BARS, maxMarkers: SLICE_MAX_MARKERS, signal: ac.signal,
      }).then(next => {
        if (!ac.signal.aborted) { setSlice(next); setFetching(false); }
      }, () => {
        if (!ac.signal.aborted) setFetching(false);
      });
    }, SLICE_DEBOUNCE_MS);
  }, [ctx, runId, instrumentId, cell]);

  useEffect(() => () => {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    abortRef.current?.abort();
  }, []);

  useEffect(() => {
    if (focusTimeMs == null || !Number.isFinite(focusTimeMs)) return;
    const [fullFrom, fullTo] = fullWindowRef.current;
    if (fullTo <= fullFrom) return;
    const windowSpan = Math.min(fullTo - fullFrom, Math.max(3_600_000, (fullTo - fullFrom) * 0.08));
    const next = clampViewportRange(focusTimeMs - windowSpan / 2, focusTimeMs + windowSpan / 2, fullFrom, fullTo);
    setViewRange(next);
    scheduleFetch(next);
  }, [focusTimeMs, scheduleFetch]);

  const updateRange = useCallback((next: [number, number]) => {
    setViewRange(next);
    scheduleFetch(next);
  }, [scheduleFetch]);

  const resetRange = useCallback(() => {
    const full: [number, number] = [...fullWindowRef.current];
    setViewRange(full);
    scheduleFetch(full);
  }, [scheduleFetch]);

  return { slice, viewRange, fetching, fullWindowRef, updateRange, resetRange };
}

export function SlicedPriceChart({
  ctx,
  runId,
  cell,
  instrumentId,
  initialSlice,
  focusTimeMs,
}: {
  ctx: ModuleContext;
  runId: string;
  cell?: number | null;
  instrumentId?: string;
  initialSlice: ChartViewportSlice;
  focusTimeMs?: number | null;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const themeVersion = useThemeVersion();
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const dragRef = useRef<{ startX: number; range: [number, number] } | null>(null);
  const { slice, viewRange, fetching, fullWindowRef, updateRange, resetRange } =
    useChartSliceViewport(ctx, runId, cell, instrumentId, initialSlice, focusTimeMs);

  const paint = useCallback(() => {
    if (canvasRef.current && containerRef.current) {
      paintSlicedCanvas(canvasRef.current, containerRef.current, slice, viewRange, focusTimeMs, hoverIdx);
    }
  }, [slice, viewRange, focusTimeMs, hoverIdx, themeVersion]);

  useEffect(() => { paint(); }, [paint]);
  useEffect(() => {
    const holder = containerRef.current;
    if (!holder || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => paint());
    ro.observe(holder);
    return () => ro.disconnect();
  }, [paint]);

  const minSpan = sliceMinSpanMs(slice.timeframe);
  const viewRangeRef = useRef(viewRange);
  viewRangeRef.current = viewRange;

  useEffect(() => {
    const holder = containerRef.current;
    if (!holder) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const rect = holder.getBoundingClientRect();
      const frac = (event.clientX - rect.left - 8) / Math.max(10, rect.width - 72);
      const [curFrom, curTo] = viewRangeRef.current;
      updateRange(zoomViewportRange(curFrom, curTo, frac, event.deltaY > 0 ? 1.25 : 0.8, fullWindowRef.current[0], fullWindowRef.current[1], minSpan));
    };
    holder.addEventListener("wheel", onWheel, { passive: false });
    return () => holder.removeEventListener("wheel", onWheel);
  }, [fullWindowRef, minSpan, updateRange]);

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const rect = containerRef.current?.getBoundingClientRect();
    if (!rect) return;
    const plotW = Math.max(10, rect.width - 72);
    if (dragRef.current) {
      const [r0, r1] = dragRef.current.range;
      const shiftMs = -((event.clientX - dragRef.current.startX) / plotW) * (r1 - r0);
      updateRange(clampViewportRange(r0 + shiftMs, r1 + shiftMs, fullWindowRef.current[0], fullWindowRef.current[1], minSpan));
      return;
    }
    const frac = (event.clientX - rect.left - 8) / plotW;
    setHoverIdx(frac < 0 || frac > 1 || !slice.bars.length ? null : findNearestBar(slice.bars, viewRange[0] + frac * (viewRange[1] - viewRange[0])));
  };

  const hovered = hoverIdx != null ? slice.bars[hoverIdx] : null;
  const isZoomed = viewRange[0] > fullWindowRef.current[0] + 1000 || viewRange[1] < fullWindowRef.current[1] - 1000;

  return (
    <div
      ref={containerRef}
      className="qx-sliced-chart"
      role="img"
      aria-label={t("Viewport-sliced price chart")}
      onPointerDown={e => {
        if ((e.target as Element | null)?.closest("button, .qx-sliced-hud")) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        dragRef.current = { startX: e.clientX, range: [...viewRange] as [number, number] };
      }}
      onPointerMove={handlePointerMove}
      onPointerUp={e => { dragRef.current = null; if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId); }}
      onPointerLeave={() => { dragRef.current = null; setHoverIdx(null); }}
      onDoubleClick={resetRange}
    >
      <canvas ref={canvasRef} className="qx-sliced-canvas" />
      <div className="qx-sliced-hud">
        {hovered ? (
          <span className="tx-num">
            {formatAxisTime(hovered[0], viewRange[1] - viewRange[0])}
            {" · "}O {formatPriceTick(hovered[1])} H {formatPriceTick(hovered[2])} L {formatPriceTick(hovered[3])} C {formatPriceTick(hovered[4])}
          </span>
        ) : (
          <span className="tx-num">
            {t("{returned} / {total} bars", { returned: nf(slice.returnedBars, 0), total: nf(slice.totalBars, 0) })}
            {slice.totalMarkers > 0 ? ` · ${t("{count} fills", { count: nf(slice.totalMarkers, 0) })}` : ""}
            {fetching ? ` · ${t("Updating…")}` : ""}
          </span>
        )}
        {isZoomed && (
          <TxButton size="sm" variant="quiet" onClick={resetRange}>
            <TxIcon name="refresh" />{t("Reset zoom")}
          </TxButton>
        )}
      </div>
    </div>
  );
}
