import type { ComponentType } from "react";

// Fixed decorative geometry; the launcher does not need a market feed or a chart instance.
const sectors = [
  [2, 2, 48, 34, .20], [53, 2, 34, 34, .10], [90, 2, 53, 18, .18],
  [90, 23, 24, 27, .11], [117, 23, 26, 27, .24], [2, 39, 26, 35, .12],
  [31, 39, 56, 35, .27], [90, 53, 53, 21, .13], [2, 77, 40, 24, .19],
  [45, 77, 42, 24, .11], [90, 77, 31, 24, .21], [124, 77, 19, 24, .09],
] as const;

const candles = [
  // High, open, close and low in screen coordinates.
  [65, 76, 70, 83], [58, 70, 61, 74], [51, 57, 65, 70], [43, 60, 49, 65],
  [38, 48, 42, 53], [31, 38, 53, 59], [40, 50, 46, 56], [27, 44, 33, 49],
  [18, 31, 23, 36], [15, 21, 31, 38], [13, 29, 17, 34],
] as const;

function MarketTiles() {
  return sectors.map(([x, y, width, height, opacity]) =>
    <rect key={x + ":" + y} x={x} y={y} width={width} height={height} rx="3" fill="currentColor"
      fillOpacity={opacity} stroke="currentColor" strokeOpacity=".24" strokeWidth=".7" />);
}

function CandlestickChart() {
  return <>
    <path d="M0 22H146 M0 48H146 M0 74H146 M30 0V104 M70 0V104 M110 0V104"
      fill="none" stroke="currentColor" strokeOpacity=".14" strokeWidth=".7" />
    <path d="M0 85 C22 85 27 69 44 65 S65 61 77 56 S98 58 110 46 S129 38 146 32"
      fill="none" stroke="currentColor" strokeOpacity=".44" strokeWidth="1.3" />
    {candles.map(([high, open, close, low], i) => {
      const x = 6 + i * 13;
      return <g key={x} stroke="currentColor" strokeWidth="1.1">
        <path d={`M${x} ${high}V${Math.min(open, close)} M${x} ${Math.max(open, close)}V${low}`} />
        <rect x={x - 3} y={Math.min(open, close)} width="6" height={Math.abs(close - open)} rx=".6"
          fill={close < open ? "currentColor" : "none"} />
      </g>;
    })}
    <g className="talyx-launcher-crosshair" fill="none" stroke="currentColor">
      <path d="M84 3V98 M8 31H143" strokeDasharray="2 3" strokeWidth=".85" />
      <circle cx="84" cy="31" r="3" fill="var(--tx-panel)" />
    </g>
  </>;
}

function NewsCards() {
  return <g stroke="currentColor" strokeLinejoin="round">
    <g fill="var(--tx-panel)" strokeOpacity=".35">
      <rect x="61" y="17" width="69" height="47" rx="6" />
      <rect x="50" y="28" width="74" height="47" rx="6" />
    </g>
    <g className="talyx-news-front">
      <rect x="36" y="40" width="82" height="47" rx="6" fill="var(--tx-panel)" strokeOpacity=".72" />
      <rect x="36" y="40" width="82" height="47" rx="6" fill="currentColor" fillOpacity=".08" stroke="none" />
      <circle cx="46" cy="51" r="2" fill="currentColor" stroke="none" />
      <path d="M53 51h21 M46 62h58 M46 70h37" fill="none" strokeWidth="2" strokeLinecap="round" strokeOpacity=".66" />
    </g>
  </g>;
}

function BacktestCurves() {
  return <g fill="none" stroke="currentColor" strokeLinejoin="round" strokeLinecap="round">
    <path d="M10 24h128 M10 49h128 M10 74h128 M38 12v76 M75 12v76 M112 12v76" strokeOpacity=".18" />
    <path d="M12 79l10-4 9 1 11-8 9 2 11-5 10 3 11-9" strokeOpacity=".52" />
    <path d="M12 79l10-5 9-8 10 3 12-15 7 4 12-12 11 3" strokeWidth="2" />
    <path className="talyx-curve-tail" pathLength="1" d="M83 59l10-3 6 2 11-6 10 3 15-8" strokeOpacity=".52" />
    <path className="talyx-curve-tail" pathLength="1" d="M83 49l10-11 6 3 10-13 10 4 16-16" strokeWidth="2" />
  </g>;
}

function ChatBubbles() {
  return <g stroke="currentColor" strokeLinejoin="round">
    <path d="M34 27h50q6 0 6 6v19q0 6-6 6H52l-10 8v-8h-8q-6 0-6-6V33q0-6 6-6Z"
      fill="currentColor" fillOpacity=".07" strokeOpacity=".44" />
    <path d="M39 38h36 M39 46h21" strokeOpacity=".5" strokeWidth="2" strokeLinecap="round" />
    <g className="talyx-chat-reply">
      <path d="M70 49h50q7 0 7 7v18q0 7-7 7h-4v8l-12-8H70q-7 0-7-7V56q0-7 7-7Z"
        fill="var(--tx-panel)" strokeOpacity=".84" />
      <g className="talyx-typing-dots" fill="currentColor" stroke="none">
        <circle cx="82" cy="65" r="2.7" /><circle cx="94" cy="65" r="2.7" /><circle cx="106" cy="65" r="2.7" />
      </g>
    </g>
  </g>;
}

function TerminalWindow() {
  return <g stroke="currentColor" fill="none" strokeLinecap="round" strokeLinejoin="round">
    <rect x="26" y="20" width="106" height="68" rx="6" fill="currentColor" fillOpacity=".06" strokeOpacity=".57" />
    <path d="M26 33h106" strokeOpacity=".35" />
    <path d="M33 27h3m4 0h3m4 0h3" strokeOpacity=".6" strokeWidth="2" />
    <path d="m39 43 5 4-5 4 M51 47h22m5 0h13 M49 57h17m6 0h12" strokeOpacity=".44" strokeWidth="2" />
    <path d="m39 66 5 4-5 4 M52 70h12" strokeWidth="2" />
    <text className="talyx-terminal-input" x="69" y="73" textLength="27" lengthAdjust="spacingAndGlyphs"
      fill="currentColor" stroke="none" fontFamily="monospace" fontSize="10">run()</text>{/* i18n-ignore: sample function call in the terminal artwork */}
    <path className="talyx-terminal-caret" d="M69 66v8" strokeWidth="2" />
  </g>;
}

function Radar() {
  return <g fill="none" stroke="currentColor" strokeOpacity=".48">
    {[15, 29, 43].map(r => <circle key={r} cx="81" cy="52" r={r} />)}
    <path d="M28 52h106M81 0v104" strokeOpacity=".22" />
    <path className="talyx-radar" d="M81 52L111 21A43 43 0 0 1 124 52Z" fill="currentColor" fillOpacity=".16" />
    <g fill="currentColor"><circle cx="62" cy="38" r="2" /><circle cx="102" cy="68" r="3" /></g>
  </g>;
}

const illustrations = new Map<string, ComponentType>([
  ["market.monitor", Radar],
  ["market", MarketTiles], ["chart", CandlestickChart], ["market.intelligence", NewsCards],
  ["quant", BacktestCurves], ["agent", ChatBubbles], ["developer", TerminalWindow],
]);

export function LauncherArtwork({ module }: { module: string }) {
  const Artwork = illustrations.get(module);
  if (!Artwork) return null;
  const scene = module === "market" ? "scene-tiles" : module === "chart" ? "scene-series" : "talyx-launcher-vignette";
  return <span className="talyx-launcher-art" aria-hidden="true">
    <svg className={`talyx-launcher-scene ${scene}`} viewBox="0 0 146 104" focusable="false">
      <Artwork />
    </svg>
  </span>;
}
