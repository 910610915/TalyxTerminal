/* Real SVG charts for the Market board: responsive sparklines, intraday/daily candles, financing balance + 000001.SH overlay, breadth histogram, and heatmap colours. */
import { useId, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { tokenValue, TxButton, TxEmpty } from "@talyx/sdk";
import { t } from "../i18n";
import { closed, halted, sessionOf } from "./day";
import { compact, num, pct } from "./format";
import { useContainerWidth } from "./polling";
import type { BoardCandle, BoardInstrument, Bucket, IntradayPoint, MarginPoint, MarketCode, Session } from "./types";

/** Measure an element's inner width & height via ResizeObserver so flex charts fill available space cleanly. */
function useContainerSize(ref: RefObject<HTMLElement | null>, fallbackW: number, fallbackH: number): { w: number; h: number } {
  const [size, setSize] = useState({ w: fallbackW, h: fallbackH });
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const style = window.getComputedStyle(el);
      const padX = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
      const padY = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
      const innerW = Math.floor(el.clientWidth - padX);
      const innerH = Math.floor(el.clientHeight - padY);
      setSize(prev => {
        const nextW = innerW > 60 ? innerW : prev.w;
        const nextH = innerH > 60 ? innerH : prev.h;
        return prev.w === nextW && prev.h === nextH ? prev : { w: nextW, h: nextH };
      });
    };
    measure();
    const obs = new ResizeObserver(measure);
    obs.observe(el);
    return () => obs.disconnect();
  }, [ref]);
  return size;
}

const fixed = (v: number, dp = 1) => (Number.isFinite(v) ? v.toFixed(dp) : "0");
const tone = (r: BoardInstrument) =>
  closed(r) ? "var(--tx-text-3)" : (r.pct ?? 0) > 0 ? "var(--tx-up)" : (r.pct ?? 0) < 0 ? "var(--tx-down)" : "var(--tx-text-2)";

/** Last N daily closes in a table row; returns null when halted or fewer than 2 real points exist. */
export function SparkDaily({ r, w, h = 16, n = 60 }: { r: BoardInstrument; w: number; h?: number; n?: number }) {
  if (halted(r)) return null;
  const pts = (r.dailySpark ?? []).filter(Number.isFinite).slice(-n);
  if (pts.length < 2) return null;
  const lo = Math.min(...pts), hi = Math.max(...pts), span = (hi - lo) || 1;
  const line = pts.map((v, i) => (i ? "L" : "M") + fixed(i / (pts.length - 1) * w) + " " + fixed(0.5 + (h - 1) * (1 - (v - lo) / span))).join("");
  const stroke = closed(r) ? "var(--tx-text-3)" : pts[pts.length - 1] >= pts[0] ? "var(--tx-up)" : "var(--tx-down)";
  return <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}><path d={line} fill="none" stroke={stroke} strokeWidth={1} strokeLinejoin="round" /></svg>;
}

/** Real intraday sparkline points only (never backfilled with daily closes or fabricated OHLC V-lines). */
export function intradaySparkPointsOf(r: Pick<BoardInstrument, "intradaySpark">): number[] {
  return (r.intradaySpark ?? []).filter(Number.isFinite);
}

/** Intraday / native-session trend line in a row; dimmed when market is closed (prices stay normal brightness). */
export function Spark({ r, w, h = 16 }: { r: BoardInstrument; w: number; h?: number }) {
  if (halted(r)) return null;
  const pts = intradaySparkPointsOf(r);
  if (pts.length < 2) {
    return <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}>
      <line x1={0} x2={w} y1={fixed(h / 2)} y2={fixed(h / 2)} stroke="var(--tx-text-4)" strokeDasharray="1 2" />
    </svg>;
  }
  const base = r.prev && Number.isFinite(r.prev) ? r.prev : pts[0];
  const rel = pts.map(p => base > 0 ? ((p - base) / base) * 100 : 0);
  const lo = Math.min(...rel, 0), hi = Math.max(...rel, 0), span = (hi - lo) || 1;
  const X = (i: number) => i / (rel.length - 1) * w;
  const Y = (v: number) => 0.5 + (h - 1) * (1 - (v - lo) / span);
  const line = rel.map((v, i) => (i ? "L" : "M") + fixed(X(i)) + " " + fixed(Y(v))).join("");
  return <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}>
    <line x1={0} x2={w} y1={fixed(Y(0))} y2={fixed(Y(0))} stroke="var(--tx-text-4)" strokeDasharray="1 2" />
    <path d={line} fill="none" stroke={tone(r)} strokeWidth={1} strokeLinejoin="round" />
  </svg>;
}

const TZ_BY_MARKET: Partial<Record<MarketCode, string>> = {
  CN: "Asia/Shanghai",
  HK: "Asia/Hong_Kong",
  US: "America/New_York",
  TW: "Asia/Taipei",
};

const localClockCache = new Map<string, Intl.DateTimeFormat>();

function localDateAndMinutes(ms: number, timeZone: string): { dateKey: string; minutes: number } | null {
  if (!Number.isFinite(ms)) return null;
  let fmt = localClockCache.get(timeZone);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat("en-CA", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    });
    localClockCache.set(timeZone, fmt);
  }
  const parts = fmt.formatToParts(new Date(ms));
  let y = "", mo = "", d = "", h = 0, mi = 0;
  for (const part of parts) {
    if (part.type === "year") y = part.value;
    else if (part.type === "month") mo = part.value;
    else if (part.type === "day") d = part.value;
    else if (part.type === "hour") h = Number(part.value);
    else if (part.type === "minute") mi = Number(part.value);
  }
  if (!y || !mo || !d) return null;
  return { dateKey: `${y}-${mo}-${d}`, minutes: (h % 24) * 60 + mi };
}

function sessionFractionForMinute(market: MarketCode, mins: number): number {
  if (market === "CN") {
    // 09:30–11:30 (120m) + 13:00–15:00 (120m) = 240m
    if (mins <= 570) return 0;
    if (mins <= 690) return (mins - 570) / 240;
    if (mins < 780) return 120 / 240;
    if (mins <= 900) return (120 + (mins - 780)) / 240;
    return 1;
  }
  if (market === "HK") {
    // 09:30–12:00 (150m) + 13:00–16:00 (180m) = 330m
    if (mins <= 570) return 0;
    if (mins <= 720) return (mins - 570) / 330;
    if (mins < 780) return 150 / 330;
    if (mins <= 960) return (150 + (mins - 780)) / 330;
    return 1;
  }
  if (market === "TW") {
    // 09:00–13:30 = 270m
    if (mins <= 540) return 0;
    if (mins >= 810) return 1;
    return (mins - 540) / 270;
  }
  // US: 09:30–16:00 = 390m
  if (mins <= 570) return 0;
  if (mins >= 960) return 1;
  return (mins - 570) / 390;
}

/** Clip intraday points to a single session/24h window and compute real timestamp x-axis fractions in [0, 1]. */
export function intradayXFractions(
  points: ReadonlyArray<IntradayPoint>,
  market: MarketCode,
  session: Session,
): { points: IntradayPoint[]; fracs: number[] } {
  const valid = points.filter(p => Number.isFinite(p.c));
  if (valid.length < 2) return { points: [], fracs: [] };

  const parsedMs = valid.map(p => Date.parse(p.t));
  const hasRealTime = parsedMs.every(Number.isFinite);
  if (!hasRealTime) {
    return {
      points: valid,
      fracs: valid.map((_, i) => i / Math.max(1, valid.length - 1)),
    };
  }

  if (session.roll || market === "CR" || market === "FX") {
    const latestMs = parsedMs[parsedMs.length - 1]!;
    const windowStart = latestMs - 86_400_000;
    const clippedPts: IntradayPoint[] = [];
    const clippedFracs: number[] = [];
    for (let i = 0; i < valid.length; i += 1) {
      const ms = parsedMs[i]!;
      if (ms < windowStart) continue;
      clippedPts.push(valid[i]!);
      clippedFracs.push(Math.max(0, Math.min(1, (ms - windowStart) / 86_400_000)));
    }
    if (clippedPts.length < 2) return { points: [], fracs: [] };
    return { points: clippedPts, fracs: clippedFracs };
  }

  const tz = TZ_BY_MARKET[market] ?? "America/New_York";
  const localInfo = parsedMs.map(ms => localDateAndMinutes(ms, tz));
  const latestDay = localInfo.reduce<string | null>((acc, info) => (info ? info.dateKey : acc), null);
  if (!latestDay) {
    return {
      points: valid,
      fracs: valid.map((_, i) => i / Math.max(1, valid.length - 1)),
    };
  }

  const dayPts: IntradayPoint[] = [];
  const dayFracs: number[] = [];
  for (let i = 0; i < valid.length; i += 1) {
    const info = localInfo[i];
    if (!info || info.dateKey !== latestDay) continue;
    dayPts.push(valid[i]!);
    dayFracs.push(sessionFractionForMinute(market, info.minutes));
  }
  if (dayPts.length < 2) return { points: [], fracs: [] };
  return { points: dayPts, fracs: dayFracs };
}

const AX = 52, GAP = 10, VH = 28;

/** Build a smooth monotone cubic Hermite (Fritsch-Carlson) SVG path for sparse series so curves never overshoot extrema. */
function smoothLinePath(xs: number[], ys: number[]): string {
  const n = xs.length;
  if (n === 0) return "";
  if (n === 1) return `M${fixed(xs[0]!, 2)} ${fixed(ys[0]!, 2)}`;
  if (n === 2 || n > 60) {
    return xs.map((x, i) => `${i ? "L" : "M"}${fixed(x, 2)} ${fixed(ys[i]!, 2)}`).join("");
  }
  const dx: number[] = new Array(n - 1);
  const d: number[] = new Array(n - 1);
  for (let i = 0; i < n - 1; i += 1) {
    dx[i] = xs[i + 1]! - xs[i]!;
    d[i] = dx[i]! !== 0 ? (ys[i + 1]! - ys[i]!) / dx[i]! : 0;
  }
  const m: number[] = new Array(n);
  m[0] = d[0]!;
  m[n - 1] = d[n - 2]!;
  for (let i = 1; i < n - 1; i += 1) {
    const prevD = d[i - 1]!;
    const nextD = d[i]!;
    if (prevD * nextD <= 0) {
      m[i] = 0;
    } else {
      m[i] = (2 * prevD * nextD) / (prevD + nextD);
    }
  }
  let path = `M${fixed(xs[0]!, 2)} ${fixed(ys[0]!, 2)}`;
  for (let i = 0; i < n - 1; i += 1) {
    const step = dx[i]! / 3;
    const c1x = xs[i]! + step;
    const c1y = ys[i]! + m[i]! * step;
    const c2x = xs[i + 1]! - step;
    const c2y = ys[i + 1]! - m[i + 1]! * step;
    path += `C${fixed(c1x, 2)} ${fixed(c1y, 2)} ${fixed(c2x, 2)} ${fixed(c2y, 2)} ${fixed(xs[i + 1]!, 2)} ${fixed(ys[i + 1]!, 2)}`;
  }
  return path;
}

/** Compute intraday running average relative (%) series: true cumulative VWAP when volume > 0, falling back to cumulative mean only when volume is unavailable. */
export function computeIntradayAvgRel(src: ReadonlyArray<{ c: number; v?: number | null }>, prev: number): number[] {
  let cumPV = 0;
  let cumV = 0;
  let cumRel = 0;
  return src.map((p, i) => {
    const rel = prev > 0 ? ((p.c - prev) / prev) * 100 : 0;
    cumRel += rel;
    const vol = p.v != null && Number.isFinite(p.v) && p.v > 0 ? p.v : 0;
    if (vol > 0) {
      cumPV += p.c * vol;
      cumV += vol;
    }
    if (cumV > 0 && prev > 0) {
      const vwap = cumPV / cumV;
      return ((vwap - prev) / prev) * 100;
    }
    return cumRel / (i + 1);
  });
}

/** Real intraday line against previous close + volume bars. Responsive width (and optional flex height) via ResizeObserver. */
export function Intraday({ r, points, w: fallbackW = 384, h: fallbackH, fill = false, onSwitchDaily }: {
  r: BoardInstrument;
  points?: IntradayPoint[];
  w?: number;
  h: number;
  fill?: boolean;
  onSwitchDaily?: () => void;
}) {
  const id = useId().replace(/:/g, "");
  const box = useRef<HTMLDivElement>(null);
  const S = sessionOf(r);
  const mapped = intradayXFractions(points ?? [], r.market, S);
  const src = mapped.points;
  const fracs = mapped.fracs;
  const vols = src.map(p => Math.max(0, p.v || 0));
  const hasVol = vols.some(v => v > 0);
  const volGap = hasVol ? GAP : 0;
  const volH = hasVol ? VH : 0;
  const measured = useContainerSize(box, fallbackW, Math.max(96, fallbackH) + volGap + volH + 18);
  const w = measured.w;
  const h = fill ? Math.max(96, measured.h - volGap - volH - 18) : fallbackH;
  const PW = Math.max(80, w - AX), V0 = h + volGap, totalH = V0 + volH + 18;
  const boxCls = fill ? "mkb-chart-fill" : undefined;
  const boxStyle = fill ? undefined : { width: "100%" };
  const svgCls = fill ? "mkb-chart-svg-fill" : undefined;
  if (src.length < 2) {
    return <div ref={box} className={boxCls} style={boxStyle}>
      <div className="mkb-intra-empty" style={{ minHeight: `${Math.max(96, fallbackH)}px` }}>
        <span className="mkb-intra-empty-text">{t("No intraday data")}</span>
        {onSwitchDaily && (
          <TxButton size="sm" variant="quiet" onClick={onSwitchDaily}>
            <span>{t("View daily chart")}</span>
          </TxButton>
        )}
      </div>
    </div>;
  }
  const prev = r.prev && Number.isFinite(r.prev) && r.prev > 0 ? r.prev : src[0]!.c;
  const rel = src.map(p => prev > 0 ? ((p.c - prev) / prev) * 100 : 0);
  const hiP = Math.max(...rel), loP = Math.min(...rel);
  const lo = Math.min(loP, 0), hi = Math.max(hiP, 0), pad = (hi - lo) * 0.14 || 0.2, y0 = lo - pad, y1 = hi + pad;
  const X = (i: number) => fracs[i]! * PW;
  const Y = (v: number) => h - (v - y0) / (y1 - y0) * h;
  const Yb = Y(0);
  const xs = rel.map((_, i) => X(i));
  const ys = rel.map(v => Y(v));
  const line = smoothLinePath(xs, ys);
  const vmax = Math.max(...vols, 1), bw = Math.max(1, PW / Math.max(S.T, rel.length) - 0.5);
  const ticks = ([[hiP, "var(--tx-text-2)"], [0, "var(--tx-text-3)"], [loP, "var(--tx-text-2)"]] as [number, string][])
    .filter((tick, i, all) => tick[0] === 0
      ? i === 1
      : (Math.abs(Y(tick[0]) - Yb) > 13 && all.findIndex(z => z[0] === tick[0]) === i));
  const area = `${line}L${fixed(xs[xs.length - 1]!, 2)} ${fixed(Yb, 2)}L${fixed(xs[0]!, 2)} ${fixed(Yb, 2)}Z`;
  const avg = computeIntradayAvgRel(src, prev);
  const avgLine = avg.map((v, i) => (i ? "L" : "M") + fixed(X(i), 2) + " " + fixed(Y(v), 2)).join("");
  const average = r.market === "CN" && r.kind !== "index";
  const midX = S.mid !== undefined ? (S.mid / S.T) * PW : PW / 2;
  return <div ref={box} className={boxCls} style={boxStyle}>
    <svg className={svgCls} width="100%" height={totalH} viewBox={`0 0 ${w} ${totalH}`}>
      <defs>
        <clipPath id={`${id}a`}><rect x={0} y={0} width={PW} height={fixed(Math.max(0, Yb), 2)} /></clipPath>
        <clipPath id={`${id}b`}><rect x={0} y={fixed(Math.max(0, Yb), 2)} width={PW} height={fixed(Math.max(0, h - Yb), 2)} /></clipPath>
        <linearGradient id={`${id}gu`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--tx-up)" stopOpacity={0.14} />
          <stop offset="100%" stopColor="var(--tx-up)" stopOpacity={0.01} />
        </linearGradient>
        <linearGradient id={`${id}gd`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--tx-down)" stopOpacity={0.01} />
          <stop offset="100%" stopColor="var(--tx-down)" stopOpacity={0.14} />
        </linearGradient>
      </defs>
      {S.mid !== undefined && <line x1={fixed(midX)} x2={fixed(midX)} y1={0} y2={V0 + volH} stroke="var(--tx-chart-grid)" />}
      <path d={area} fill={`url(#${id}gu)`} clipPath={`url(#${id}a)`} />
      <path d={area} fill={`url(#${id}gd)`} clipPath={`url(#${id}b)`} />
      <line x1={0} x2={PW} y1={fixed(Yb)} y2={fixed(Yb)} stroke="var(--tx-text-4)" strokeDasharray="2 3" />
      {average && <path d={avgLine} fill="none" stroke="var(--tx-series-5)" strokeWidth={1} opacity={0.75} />}
      <path d={line} fill="none" stroke="var(--tx-text)" strokeWidth={1.15} strokeLinecap="round" strokeLinejoin="round" />
      <circle cx={fixed(xs[xs.length - 1]!, 2)} cy={fixed(ys[ys.length - 1]!, 2)} r={2} fill="var(--tx-text)" />
      {hasVol && <g fill="var(--tx-text-4)">{vols.map((v, i) => v > 0 ? <rect key={i} x={fixed(X(i) - bw / 2, 2)} y={fixed(V0 + volH - v / vmax * volH)} width={fixed(bw, 2)} height={fixed(v / vmax * volH)} /> : null)}</g>}
      {ticks.map(([value, fill], i) => <text key={`${i}-${value}`} className="ax" x={w} y={fixed(Y(value) + 3.5)} textAnchor="end" style={{ fill }}>{value === 0 ? num(prev, r.dp) : pct(value)}</text>)}
      <text className="ax" x={0} y={V0 + volH + 14}>{S.labels[0]}</text>
      {S.labels[1] && <text className="ax" x={fixed(midX)} y={V0 + volH + 14} textAnchor="middle">{S.labels[1]}</text>}
      <text className="ax" x={PW} y={V0 + volH + 14} textAnchor="end">{S.labels[2]}</text>
    </svg>
  </div>;
}

/** Deduplicated X-axis tick indices for daily candlesticks so short series (n <= 3) never print duplicate dates. */
export function dailyAxisIndices(n: number): number[] {
  if (n <= 0) return [];
  return Array.from(new Set([0, Math.floor(n / 3), Math.floor(2 * n / 3), n - 1]));
}

/** Resolve a finite last price and clamp its plotted value inside [y0, y1]. */
export function clampDailyLastPx(last: number | null | undefined, fallback: number, y0: number, y1: number): { labelPx: number; plotPx: number } {
  const labelPx = last != null && Number.isFinite(last) ? last : fallback;
  const plotPx = Math.min(y1, Math.max(y0, labelPx));
  return { labelPx, plotPx };
}

/** Real daily candlesticks (up to 120 bars) with volume. Responsive width via ResizeObserver. */
export function Daily({ r, candles, w: fallbackW = 384, h }: { r: BoardInstrument; candles?: BoardCandle[]; w?: number; h: number }) {
  const box = useRef<HTMLDivElement>(null);
  const w = useContainerWidth(box, fallbackW);
  const PW = Math.max(80, w - AX), V0 = h + GAP;
  const c = (candles ?? []).filter(k =>
    Number.isFinite(k.o) && Number.isFinite(k.h) && Number.isFinite(k.l) && Number.isFinite(k.c),
  );
  if (c.length < 2) {
    return <div ref={box} style={{ width: "100%" }}>
      <svg width="100%" height={V0 + VH + 18} viewBox={`0 0 ${w} ${V0 + VH + 18}`}>
        <line x1={0} x2={PW} y1={fixed(h / 2)} y2={fixed(h / 2)} stroke="var(--tx-text-4)" strokeDasharray="2 3" />
      </svg>
    </div>;
  }
  const n = c.length, step = PW / n, bw = Math.max(1, Math.floor(step) - 1);
  const hi = Math.max(...c.map(k => Math.max(k.h, k.o, k.c))), lo = Math.min(...c.map(k => Math.min(k.l, k.o, k.c)));
  const pad = (hi - lo) * 0.06 || 0.5, y0 = lo - pad, y1 = hi + pad;
  const Y = (v: number) => h - (v - y0) / (y1 - y0) * h, X = (i: number) => Math.round(i * step) + 0.5;
  const vmax = Math.max(...c.map(k => k.v || 0), 1);
  let up = "", down = "", volUp = "", volDown = "";
  c.forEach((k, i) => {
    const x = X(i), top = Y(Math.max(k.o, k.c)), bottom = Y(Math.min(k.o, k.c)), bh = Math.max(1, bottom - top), vh = (k.v || 0) / vmax * VH;
    const body = `M${fixed(x + bw / 2)} ${fixed(Y(k.h))}V${fixed(Y(k.l))}M${x} ${fixed(top)}h${bw}v${fixed(bh)}h${-bw}Z`;
    const bar = vh > 0 ? `M${x} ${fixed(V0 + VH - vh)}h${bw}v${fixed(vh)}h${-bw}Z` : "";
    if (k.c >= k.o) { up += body; volUp += bar; } else { down += body; volDown += bar; }
  });
  const { labelPx, plotPx } = clampDailyLastPx(r.last, c[c.length - 1].c, y0, y1);
  const ticks = ([[hi, hi, "var(--tx-text-2)"], [labelPx, plotPx, "var(--tx-text)"], [lo, lo, "var(--tx-text-2)"]] as [number, number, string][])
    .filter((tick, i) => i !== 1 || (Math.abs(Y(tick[1]) - Y(hi)) > 13 && Math.abs(Y(tick[1]) - Y(lo)) > 13));
  const dateIdx = dailyAxisIndices(n);
  return <div ref={box} style={{ width: "100%" }}>
    <svg width="100%" height={V0 + VH + 18} viewBox={`0 0 ${w} ${V0 + VH + 18}`} shapeRendering="crispEdges">
      <line x1={0} x2={PW} y1={fixed(Y(plotPx))} y2={fixed(Y(plotPx))} stroke="var(--tx-text-4)" strokeDasharray="2 3" />
      <path d={up} fill="var(--tx-up)" stroke="var(--tx-up)" strokeWidth={1} />
      <path d={down} fill="var(--tx-down)" stroke="var(--tx-down)" strokeWidth={1} />
      <path d={volUp} fill="var(--tx-up)" opacity={0.45} /><path d={volDown} fill="var(--tx-down)" opacity={0.45} />
      {ticks.map(([labelVal, plotVal, fill], i) => <text key={i} className="ax" x={w} y={fixed(Y(plotVal) + 3.5)} textAnchor="end" style={{ fill }}>{num(labelVal, r.dp)}</text>)}
      {dateIdx.map((idx, i) => <text key={idx} className="ax" x={fixed(X(idx))} y={V0 + VH + 14} textAnchor={i === dateIdx.length - 1 && dateIdx.length > 1 ? "end" : "start"}>{(c[idx]?.t || "").slice(2, 7)}</text>)}
    </svg>
  </div>;
}

/** Financing balance 2-year line chart overlaid with 000001.SH (SSE Composite) comparison line. */
export function BalanceChart({ values }: { values: MarginPoint[] }) {
  const box = useRef<HTMLDivElement>(null);
  const measured = useContainerSize(box, 384, 178);
  const W = measured.w;
  const PW = Math.max(80, W - 56), H = Math.max(104, measured.h - 18);
  const pts = values
    .map(v => ({
      date: v.date,
      bal: v.financingBalance ?? v.totalBalance ?? (v.balance != null ? v.balance * 1e8 : null),
      sse: v.sseClose ?? null,
    }))
    .filter((v): v is { date: string; bal: number; sse: number | null } => v.bal != null && Number.isFinite(v.bal));

  if (pts.length < 2) {
    return <div className="mkb-bal-wrap">
      <div className="mkb-bal-legend">
        <span><i className="mkb-bal-l1" />{t("Financing balance")}</span>
      </div>
      <div ref={box} className="mkb-chart-fill mkb-bal-plot">
        <TxEmpty title={t("No financing balance data")} />
      </div>
    </div>;
  }
  const nums = pts.map(p => p.bal);
  const n = nums.length, lo = Math.min(...nums), hi = Math.max(...nums), pad = (hi - lo) * 0.08 || 1, y0 = lo - pad, y1 = hi + pad;
  const X = (i: number) => i / (n - 1) * PW, Y = (v: number) => H - (v - y0) / (y1 - y0) * H;
  const gridVals = [lo, (lo + hi) / 2, hi];

  const sseNums = pts.map(p => p.sse).filter((v): v is number => v != null && Number.isFinite(v));
  let ssePath = "";
  if (sseNums.length >= 2) {
    const sLo = Math.min(...sseNums), sHi = Math.max(...sseNums), sPad = (sHi - sLo) * 0.08 || 1;
    const sy0 = sLo - sPad, sy1 = sHi + sPad;
    const Ys = (v: number) => H - (v - sy0) / (sy1 - sy0) * H;
    let started = false;
    pts.forEach((p, i) => {
      if (p.sse == null || !Number.isFinite(p.sse)) return;
      ssePath += (started ? "L" : "M") + fixed(X(i)) + " " + fixed(Ys(p.sse));
      started = true;
    });
  }

  return <div className="mkb-bal-wrap">
    <div className="mkb-bal-legend">
      <span><i className="mkb-bal-l1" />{t("Financing balance")}</span>
      {ssePath && <span><i className="mkb-bal-l2" />{t("SSE Composite")} (000001.SH)</span>}
    </div>
    <div ref={box} className="mkb-chart-fill mkb-bal-plot">
      <svg className="mkb-chart-svg-fill" width="100%" height={H + 18} viewBox={`0 0 ${W} ${H + 18}`}>
        {gridVals.map((v, i) => <g key={i}>
          <line x1={0} x2={PW} y1={fixed(Y(v))} y2={fixed(Y(v))} stroke="var(--tx-chart-grid)" />
          <text className="ax" x={W} y={fixed(Y(v) + 3.5)} textAnchor="end">{compact(v)}</text>
        </g>)}
        {ssePath && <path d={ssePath} fill="none" stroke="var(--tx-series-1)" strokeWidth={1.1} strokeDasharray="3 2" opacity={0.85} />}
        <path d={nums.map((v, i) => (i ? "L" : "M") + fixed(X(i)) + " " + fixed(Y(v))).join("")} fill="none" stroke="var(--tx-text)" strokeWidth={1.35} strokeLinejoin="round" />
        <circle cx={PW} cy={fixed(Y(nums[n - 1]))} r={2.25} fill="var(--tx-text)" />
        {[0, Math.floor(n / 2), n - 1].map((idx, i) => <text key={i} className="ax" x={fixed(X(idx))} y={H + 14} textAnchor={i === 2 ? "end" : "start"}>{pts[idx].date.slice(0, 7)}</text>)}
      </svg>
    </div>
  </div>;
}

/** Resolve histogram bar fill colour even when no dedicated flat bucket exists (mid === -1). */
export function spreadBucketFill(b: Bucket, i: number, totalBuckets: number, mid: number): string {
  if (b.flat) return "var(--tx-text-3)";
  const split = mid >= 0 ? mid : Math.floor(totalBuckets / 2);
  return i < split ? "var(--tx-down)" : "var(--tx-up)";
}

/** Breadth distribution histogram. Responsive width via ResizeObserver. */
export function Spread({ buckets, w: fallbackW = 384, edges, ends, flat }: { buckets: Bucket[]; w?: number; edges: string[]; ends?: [string, string]; flat?: string }) {
  const box = useRef<HTMLDivElement>(null);
  const w = useContainerWidth(box, fallbackW);
  const H = 58, TOP = 13, slot = w / Math.max(1, buckets.length), bw = Math.max(4, slot - 8);
  const max = Math.max(...buckets.map(b => b.n), 1), mid = buckets.findIndex(b => b.flat);
  const fillOf = (b: Bucket, i: number) => spreadBucketFill(b, i, buckets.length, mid);
  return <div ref={box} style={{ width: "100%" }}>
    <svg className="mkb-dist" width="100%" height={TOP + H + 16} viewBox={`0 0 ${w} ${TOP + H + 16}`}>
      {buckets.map((b, i) => {
        const bh = Math.max(1.5, b.n / max * H), cx = i * slot + slot / 2;
        return <g key={i}>
          <rect x={fixed(cx - bw / 2)} y={fixed(TOP + H - bh)} width={fixed(bw)} height={fixed(bh)} fill={fillOf(b, i)} opacity={(ends && (i === 0 || i === buckets.length - 1)) || b.flat ? 1 : 0.78} />
          {b.n > 0 && <text className="n" x={fixed(cx)} y={fixed(TOP + H - bh - 4)} textAnchor="middle">{b.n}</text>}
        </g>;
      })}
      <line x1={0} x2={w} y1={TOP + H + 0.5} y2={TOP + H + 0.5} stroke="var(--tx-line-2)" />
      {edges.map((label, i) => label && <text key={i} className="n" x={fixed((i + 1) * slot)} y={TOP + H + 13} textAnchor="middle" style={{ fill: "var(--tx-text-3)" }}>{label}</text>)}
      {flat && mid >= 0 && <text className="l" x={fixed((mid + 0.5) * slot)} y={TOP + H + 13} textAnchor="middle">{flat}</text>}
      {ends && <><text className="l" x={0} y={TOP + H + 13}>{ends[0]}</text>
      <text className="l" x={w} y={TOP + H + 13} textAnchor="end">{ends[1]}</text></>}
    </svg>
  </div>;
}

function rgbOf(name: string): [number, number, number] {
  let value = tokenValue(name).trim();
  for (let depth = 0; value.startsWith("var(") && depth < 4; depth += 1) value = tokenValue(value.slice(4, value.indexOf(")")).trim()).trim();
  const hex = value.replace("#", "");
  if (hex.length < 6) return [120, 120, 120];
  return [0, 2, 4].map(at => parseInt(hex.slice(at, at + 2), 16)) as [number, number, number];
}

export function heat(p: number, cap: number): string {
  if (Math.abs(p) < 0.05) return "var(--tx-raised)";
  const redUp = document.documentElement.dataset.upColor === "red-up", red = (p > 0) === redUp, tVal = Math.min(1, Math.abs(p) / cap);
  const share = (13 + tVal * (red ? 43 : 55)) / 100, a = rgbOf(p > 0 ? "--tx-up" : "--tx-down"), b = rgbOf("--tx-card");
  const [r, g, bl] = a.map((x, i) => Math.round(x * share + b[i] * (1 - share)));
  return `rgb(${r}, ${g}, ${bl})`;
}

export function Scale({ cap }: { cap: number }) {
  return <span className="mkb-scale"><span className="mkb-num">−{cap}%</span>
    <i>{[-1, -0.65, -0.33, -0.08, 0, 0.08, 0.33, 0.65, 1].map(k => <b key={k} style={{ background: heat(k * cap, cap) }} />)}</i>
    <span className="mkb-num">+{cap}%</span></span>;
}
