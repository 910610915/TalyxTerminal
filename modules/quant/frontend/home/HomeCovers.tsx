/* Bespoke 16:8 vector artwork covers for the 4 equal-rank Quant research entries.
   Every colour uses ONLY valid --tx-* design tokens so dark/light themes and up/down preferences adapt natively. */
import { useId } from "react";
import type { ResearchKind } from "../objects";

function smoothPath(points: [number, number][]): string {
  if (points.length < 2) return "";
  let d = `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`;
  for (let i = 1; i < points.length; i += 1) {
    const prev = points[i - 1];
    const curr = points[i];
    const midX = ((prev[0] + curr[0]) / 2).toFixed(1);
    d += ` Q ${prev[0].toFixed(1)} ${prev[1].toFixed(1)} ${midX} ${((prev[1] + curr[1]) / 2).toFixed(1)}`;
  }
  const last = points[points.length - 1];
  d += ` T ${last[0].toFixed(1)} ${last[1].toFixed(1)}`;
  return d;
}

function polylinePath(points: [number, number][]): string {
  return points.map(([x, y], index) => `${index === 0 ? "M" : "L"} ${x.toFixed(1)} ${y.toFixed(1)}`).join(" ");
}

function SignalCover({ uid }: { uid: string }) {
  const steps = Array.from({ length: 22 }, (_, i) => i);
  const xAt = (i: number) => 22 + (i / 21) * 268;
  const wave = (seed: number, i: number) => Math.sin(i * 0.55 + seed * 1.4) * 3.1 + Math.cos(i * 1.15 + seed) * 1.3;

  const quantiles: { color: string; slope: number; width: number; opacity: number }[] = [
    { color: "var(--tx-chart-order-1)", slope: -1.15, width: 1.3, opacity: 0.82 },
    { color: "var(--tx-chart-order-2)", slope: -0.52, width: 1.25, opacity: 0.85 },
    { color: "var(--tx-chart-order-3)", slope: 0.14, width: 1.25, opacity: 0.88 },
    { color: "var(--tx-chart-order-4)", slope: 0.92, width: 1.45, opacity: 0.95 },
    { color: "var(--tx-text)", slope: 1.72, width: 1.85, opacity: 1.0 },
  ];

  const curves = quantiles.map((q, idx) =>
    steps.map((i): [number, number] => {
      const t = i / 21;
      const y = 78 - q.slope * t * 30 + wave(idx + 1, i) * Math.pow(t, 0.75);
      return [xAt(i), y];
    }),
  );

  const topCurve = curves[4];
  const topEnd = topCurve[topCurve.length - 1];
  const topArea = `${smoothPath(topCurve)} L ${topEnd[0].toFixed(1)} 78 L 22 78 Z`;

  const icBars = [
    0.42, 0.65, -0.22, 0.54, 0.78, 0.35, -0.18, 0.62, 0.85, 0.48, 0.31, -0.28,
    0.58, 0.92, 0.72, 0.44, -0.14, 0.66, 0.88, 0.76, 0.94, 0.81,
  ];

  return (
    <>
      <defs>
        <linearGradient id={`${uid}-sig-top`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--tx-chart-order-4)" stopOpacity="0.22" />
          <stop offset="100%" stopColor="var(--tx-clear)" stopOpacity="0" />
        </linearGradient>
        <radialGradient id={`${uid}-sig-glow`} cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="var(--tx-ember)" stopOpacity="0.45" />
          <stop offset="100%" stopColor="var(--tx-clear)" stopOpacity="0" />
        </radialGradient>
      </defs>

      {[32, 55, 101].map(y => (
        <line key={y} x1="18" y1={y} x2="302" y2={y} stroke="var(--tx-chart-grid)" strokeWidth="1" />
      ))}
      {[88, 156, 224].map(x => (
        <line key={x} x1={x} y1="16" x2={x} y2="144" stroke="var(--tx-chart-grid)" strokeWidth="1" />
      ))}

      <line x1="18" y1="78" x2="302" y2="78" stroke="var(--tx-chart-reference)" strokeWidth="1" strokeDasharray="3 3" opacity="0.7" />
      <line x1="20" y1="132" x2="300" y2="132" stroke="var(--tx-line)" strokeWidth="1" />
      {icBars.map((val, idx) => {
        const x = 22 + idx * 12.6;
        const h = Math.abs(val) * 18;
        const y = val >= 0 ? 132 - h : 132;
        return (
          <rect
            key={idx}
            x={x.toFixed(1)}
            y={y.toFixed(1)}
            width="6.5"
            height={h.toFixed(1)}
            rx="1.5"
            fill={val >= 0 ? "var(--tx-chart-order-4)" : "var(--tx-chart-order-1)"}
            fillOpacity={val >= 0 ? 0.28 : 0.24}
          />
        );
      })}

      <path d={topArea} fill={`url(#${uid}-sig-top)`} />

      {curves.map((pts, idx) => (
        <path
          key={idx}
          d={smoothPath(pts)}
          fill="none"
          stroke={quantiles[idx].color}
          strokeWidth={quantiles[idx].width}
          strokeOpacity={quantiles[idx].opacity}
          strokeLinecap="round"
        />
      ))}

      <circle cx="22" cy="78" r="2.2" fill="var(--tx-text-3)" />
      <circle cx={topEnd[0]} cy={topEnd[1]} r="13" fill={`url(#${uid}-sig-glow)`} />
      <circle cx={topEnd[0]} cy={topEnd[1]} r="4.5" fill="var(--tx-panel)" stroke="var(--tx-ember)" strokeWidth="1.6" />
      <circle cx={topEnd[0]} cy={topEnd[1]} r="1.8" fill="var(--tx-text)" />

      <text x="296" y={topEnd[1] - 7} textAnchor="end" fill="var(--tx-text-2)" fontSize="8.5" fontFamily="var(--tx-font-mono)">Q5</text>
      <text x="296" y={curves[0][curves[0].length - 1][1] + 10} textAnchor="end" fill="var(--tx-text-4)" fontSize="8.5" fontFamily="var(--tx-font-mono)">Q1</text>
    </>
  );
}

function AllocationCover({ uid }: { uid: string }) {
  const steps = Array.from({ length: 17 }, (_, i) => i);
  const xAt = (i: number) => 22 + (i / 16) * 276;
  const topY = 28;
  const botY = 136;
  const span = botY - topY;

  const w1 = steps.map(i => 0.27 + Math.sin(i * 0.42) * 0.045 + (i / 16) * 0.04);
  const w2 = steps.map(i => 0.25 + Math.cos(i * 0.36 + 0.8) * 0.04);
  const w3 = steps.map(i => 0.24 + Math.sin(i * 0.5 + 1.9) * 0.035 - (i / 16) * 0.025);

  const b0 = steps.map((i): [number, number] => [xAt(i), topY + Math.sin(i * 0.32 + 0.4) * 3.5]);
  const b1 = steps.map((i): [number, number] => [xAt(i), topY + w1[i] * span]);
  const b2 = steps.map((i): [number, number] => [xAt(i), topY + (w1[i] + w2[i]) * span]);
  const b3 = steps.map((i): [number, number] => [xAt(i), topY + (w1[i] + w2[i] + w3[i]) * span]);
  const b4 = steps.map((i): [number, number] => [xAt(i), botY]);

  const smoothBand = (upper: [number, number][], lower: [number, number][]) =>
    `${smoothPath(upper)} L ${[...lower].reverse().map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L ")} Z`;

  const quarters = [4, 8, 12];
  const bands = [
    { id: "s1", color: "var(--tx-series-1)", upper: b0, lower: b1 },
    { id: "s2", color: "var(--tx-series-2)", upper: b1, lower: b2 },
    { id: "s3", color: "var(--tx-series-3)", upper: b2, lower: b3 },
    { id: "s4", color: "var(--tx-series-4)", upper: b3, lower: b4 },
  ];

  return (
    <>
      <defs>
        {bands.map(b => (
          <linearGradient key={b.id} id={`${uid}-alloc-${b.id}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={b.color} stopOpacity="0.22" />
            <stop offset="100%" stopColor={b.color} stopOpacity="0.04" />
          </linearGradient>
        ))}
        <linearGradient id={`${uid}-alloc-edge`} x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stopColor="var(--tx-text)" stopOpacity="0.15" />
          <stop offset="12%" stopColor="var(--tx-text)" stopOpacity="1" />
          <stop offset="88%" stopColor="var(--tx-text)" stopOpacity="1" />
          <stop offset="100%" stopColor="var(--tx-text)" stopOpacity="0.25" />
        </linearGradient>
        <mask id={`${uid}-alloc-mask`}>
          <rect x="0" y="0" width="320" height="160" fill={`url(#${uid}-alloc-edge)`} />
        </mask>
      </defs>

      {[42, 74, 106, 136].map(y => (
        <line key={y} x1="16" y1={y} x2="304" y2={y} stroke="var(--tx-chart-grid)" strokeWidth="1" />
      ))}

      <g mask={`url(#${uid}-alloc-mask)`}>
        {bands.map(b => (
          <path key={b.id} d={smoothBand(b.upper, b.lower)} fill={`url(#${uid}-alloc-${b.id})`} />
        ))}
        {quarters.map(qIdx => (
          <line
            key={qIdx}
            x1={xAt(qIdx)}
            y1={topY - 6}
            x2={xAt(qIdx)}
            y2={botY}
            stroke="var(--tx-chart-grid)"
            strokeWidth="1"
            strokeDasharray="2 3"
          />
        ))}
        <path d={smoothPath(b0)} fill="none" stroke="var(--tx-series-1)" strokeWidth="1.25" strokeOpacity="0.72" />
        <path d={smoothPath(b1)} fill="none" stroke="var(--tx-series-2)" strokeWidth="1.35" strokeOpacity="0.9" />
        <path d={smoothPath(b2)} fill="none" stroke="var(--tx-series-3)" strokeWidth="1.35" strokeOpacity="0.9" />
        <path d={smoothPath(b3)} fill="none" stroke="var(--tx-series-4)" strokeWidth="1.35" strokeOpacity="0.88" />
      </g>

      {quarters.map(qIdx => (
        <g key={qIdx}>
          <circle cx={b1[qIdx][0]} cy={b1[qIdx][1]} r="2.4" fill="var(--tx-panel)" stroke="var(--tx-series-2)" strokeWidth="1.3" />
          <circle cx={b2[qIdx][0]} cy={b2[qIdx][1]} r="2.4" fill="var(--tx-panel)" stroke="var(--tx-series-3)" strokeWidth="1.3" />
          <circle cx={b3[qIdx][0]} cy={b3[qIdx][1]} r="2.4" fill="var(--tx-panel)" stroke="var(--tx-series-4)" strokeWidth="1.3" />
        </g>
      ))}
    </>
  );
}

function StrategyCover({ uid }: { uid: string }) {
  const candles: { x: number; o: number; c: number; h: number; l: number }[] = [
    { x: 26, o: 102, c: 96, h: 92, l: 106 },
    { x: 40, o: 96, c: 91, h: 86, l: 99 },
    { x: 54, o: 91, c: 95, h: 89, l: 99 },
    { x: 68, o: 95, c: 88, h: 84, l: 97 },
    { x: 82, o: 88, c: 82, h: 77, l: 90 },
    { x: 96, o: 82, c: 87, h: 80, l: 92 },
    { x: 110, o: 87, c: 92, h: 84, l: 97 },
    { x: 124, o: 92, c: 85, h: 80, l: 94 },
    { x: 138, o: 85, c: 76, h: 71, l: 87 },
    { x: 152, o: 76, c: 71, h: 66, l: 79 },
    { x: 166, o: 71, c: 75, h: 68, l: 79 },
    { x: 180, o: 75, c: 67, h: 62, l: 78 },
    { x: 194, o: 67, c: 61, h: 55, l: 70 },
    { x: 208, o: 61, c: 68, h: 58, l: 74 },
    { x: 222, o: 68, c: 62, h: 57, l: 71 },
    { x: 236, o: 62, c: 53, h: 48, l: 64 },
    { x: 250, o: 53, c: 47, h: 41, l: 56 },
    { x: 264, o: 47, c: 51, h: 44, l: 55 },
    { x: 278, o: 51, c: 42, h: 36, l: 52 },
    { x: 292, o: 42, c: 35, h: 30, l: 44 },
  ];

  const equityPts: [number, number][] = candles.map((c, idx) => [c.x, Math.max(26, c.c - 7 - idx * 0.15)]);
  const ddBase = 120;
  const ddDepth = [0, 0, 4, 2, 0, 6, 14, 9, 2, 0, 5, 1, 0, 11, 7, 1, 0, 6, 1, 0];
  const ddPts: [number, number][] = candles.map((c, idx) => [c.x, ddBase + ddDepth[idx] * 1.45]);
  const ddArea = `M ${candles[0].x} ${ddBase} ${polylinePath(ddPts).replace(/^M/, "L")} L ${candles[candles.length - 1].x} ${ddBase} Z`;
  const eqEnd = equityPts[equityPts.length - 1];
  const eqArea = `${smoothPath(equityPts)} L ${eqEnd[0]} ${ddBase} L ${equityPts[0][0]} ${ddBase} Z`;

  return (
    <>
      <defs>
        <linearGradient id={`${uid}-st-eq`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--tx-white-14)" stopOpacity="0.85" />
          <stop offset="100%" stopColor="var(--tx-clear)" stopOpacity="0" />
        </linearGradient>
        <linearGradient id={`${uid}-st-dd`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--tx-down)" stopOpacity="0.28" />
          <stop offset="100%" stopColor="var(--tx-down)" stopOpacity="0.06" />
        </linearGradient>
        <radialGradient id={`${uid}-st-ember`} cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="var(--tx-ember)" stopOpacity="0.55" />
          <stop offset="100%" stopColor="var(--tx-clear)" stopOpacity="0" />
        </radialGradient>
      </defs>

      {[38, 76, 120].map(y => (
        <line key={y} x1="18" y1={y} x2="302" y2={y} stroke="var(--tx-chart-grid)" strokeWidth="1" />
      ))}

      <path d={ddArea} fill={`url(#${uid}-st-dd)`} />
      <path d={polylinePath(ddPts)} fill="none" stroke="var(--tx-down)" strokeOpacity="0.55" strokeWidth="1" />

      {candles.map(c => {
        const up = c.c <= c.o;
        const color = up ? "var(--tx-up)" : "var(--tx-down)";
        const top = Math.min(c.o, c.c);
        const height = Math.max(2.5, Math.abs(c.c - c.o));
        return (
          <g key={c.x} opacity="0.48">
            <line x1={c.x} y1={c.h} x2={c.x} y2={c.l} stroke={color} strokeWidth="1" />
            <rect x={c.x - 3} y={top} width="6" height={height} rx="1" fill={color} />
          </g>
        );
      })}

      <path d={eqArea} fill={`url(#${uid}-st-eq)`} />
      <path d={smoothPath(equityPts)} fill="none" stroke="var(--tx-text)" strokeWidth="1.9" strokeLinecap="round" />

      <polygon points="68,94 64,101 72,101" fill="var(--tx-up)" />
      <polygon points="124,91 120,98 128,98" fill="var(--tx-up)" />
      <polygon points="194,50 190,43 198,43" fill="var(--tx-down)" />
      <polygon points="222,67 218,74 226,74" fill="var(--tx-up)" />

      <circle cx={eqEnd[0]} cy={eqEnd[1]} r="16" fill={`url(#${uid}-st-ember)`} />
      <circle cx={eqEnd[0]} cy={eqEnd[1]} r="4.6" fill="var(--tx-panel)" stroke="var(--tx-ember)" strokeWidth="1.8" />
      <circle cx={eqEnd[0]} cy={eqEnd[1]} r="1.9" fill="var(--tx-ember-text)" />
    </>
  );
}

function NotebookCover({ uid }: { uid: string }) {
  const bars = [18, 28, 42, 54, 64, 58, 44, 32, 22];
  const trendPts: [number, number][] = bars.map((h, idx) => [194 + idx * 12, 114 - h * 0.92]);

  return (
    <>
      <defs>
        <linearGradient id={`${uid}-nb-bar`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="var(--tx-series-1)" stopOpacity="0.65" />
          <stop offset="100%" stopColor="var(--tx-series-1)" stopOpacity="0.16" />
        </linearGradient>
      </defs>

      <rect x="20" y="22" width="136" height="62" rx="6" fill="var(--tx-white-025)" stroke="var(--tx-line-2)" strokeWidth="1" />
      <rect x="20" y="29" width="2.5" height="48" rx="1.2" fill="var(--tx-ember)" />
      <text x="30" y="39" fill="var(--tx-text-4)" fontSize="8" fontFamily="var(--tx-font-mono)">[1]</text>

      <rect x="48" y="34" width="24" height="4.5" rx="2" fill="var(--tx-ember-text)" fillOpacity="0.85" />
      <rect x="76" y="34" width="44" height="4.5" rx="2" fill="var(--tx-white-20)" />
      <rect x="124" y="34" width="18" height="4.5" rx="2" fill="var(--tx-series-1)" fillOpacity="0.7" />

      <rect x="54" y="46" width="32" height="4.5" rx="2" fill="var(--tx-series-1)" fillOpacity="0.75" />
      <rect x="90" y="46" width="52" height="4.5" rx="2" fill="var(--tx-white-14)" />

      <rect x="54" y="58" width="18" height="4.5" rx="2" fill="var(--tx-series-4)" fillOpacity="0.75" />
      <rect x="76" y="58" width="38" height="4.5" rx="2" fill="var(--tx-white-16)" />
      <rect x="118" y="58" width="20" height="4.5" rx="2" fill="var(--tx-series-2)" fillOpacity="0.65" />

      <rect x="48" y="70" width="60" height="4.5" rx="2" fill="var(--tx-white-10)" />

      <rect x="20" y="94" width="136" height="44" rx="6" fill="var(--tx-white-015)" stroke="var(--tx-line)" strokeWidth="1" />
      <text x="30" y="110" fill="var(--tx-text-4)" fontSize="8" fontFamily="var(--tx-font-mono)">[2]</text>
      <rect x="48" y="105" width="36" height="4.5" rx="2" fill="var(--tx-white-14)" />
      <rect x="88" y="105" width="46" height="4.5" rx="2" fill="var(--tx-white-08)" />
      <rect x="48" y="117" width="76" height="4.5" rx="2" fill="var(--tx-white-08)" />

      <line x1="156" y1="54" x2="176" y2="54" stroke="var(--tx-line-2)" strokeWidth="1" strokeDasharray="2 2" />
      <circle cx="176" cy="54" r="2.2" fill="var(--tx-ember)" />

      <rect x="176" y="22" width="124" height="116" rx="6" fill="var(--tx-panel)" stroke="var(--tx-line-2)" strokeWidth="1" />
      <line x1="186" y1="44" x2="290" y2="44" stroke="var(--tx-chart-grid)" strokeWidth="1" />
      <line x1="186" y1="78" x2="290" y2="78" stroke="var(--tx-chart-grid)" strokeWidth="1" />
      <line x1="186" y1="114" x2="290" y2="114" stroke="var(--tx-line-2)" strokeWidth="1" />

      {bars.map((h, idx) => (
        <rect
          key={idx}
          x={190 + idx * 12}
          y={114 - h * 0.85}
          width="7.5"
          height={h * 0.85}
          rx="1.8"
          fill={`url(#${uid}-nb-bar)`}
        />
      ))}

      <path d={smoothPath(trendPts)} fill="none" stroke="var(--tx-ember-text)" strokeWidth="1.7" strokeLinecap="round" />
      <circle cx={trendPts[4][0]} cy={trendPts[4][1]} r="3.4" fill="var(--tx-panel)" stroke="var(--tx-ember)" strokeWidth="1.5" />

      <rect x="188" y="124" width="38" height="3.5" rx="1.5" fill="var(--tx-white-14)" />
      <rect x="260" y="124" width="28" height="3.5" rx="1.5" fill="var(--tx-white-08)" />
    </>
  );
}

export function HomeCoverArt({ kind }: { kind: ResearchKind }) {
  const uid = useId().replace(/:/g, "");
  return (
    <svg className="qv2-cover-svg" viewBox="0 0 320 160" preserveAspectRatio="xMidYMid slice" aria-hidden="true" focusable="false">
      {kind === "signal" && <SignalCover uid={uid} />}
      {kind === "allocation" && <AllocationCover uid={uid} />}
      {kind === "strategy" && <StrategyCover uid={uid} />}
      {kind === "notebook" && <NotebookCover uid={uid} />}
    </svg>
  );
}
