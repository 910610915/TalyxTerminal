/* Treemap heatmap: index or market members grouped by industry/category, sized by cap/turnover, colored by change. */
import { useLayoutEffect, useRef, useState } from "react";
import { TxEmpty } from "@talyx/sdk";
import { t } from "../i18n";
import { dir, pct } from "./format";
import { heat } from "./charts";
import type { MapGroup, MapStock } from "./types";

interface Rect<T> { item: T; x: number; y: number; w: number; h: number }

function squarify<T>(items: { v: number; item: T }[], x: number, y: number, w: number, h: number, out: Rect<T>[]): void {
  const positive = items.filter(i => i.v > 0);
  const total = positive.reduce((s, i) => s + i.v, 0);
  if (!positive.length || total <= 0 || w <= 0 || h <= 0) return;
  let row: typeof positive = [];
  const rest = positive.slice(), side = Math.min(w, h), scale = w * h / total;
  const worst = (r: typeof positive) => {
    const s = r.reduce((a, i) => a + i.v * scale, 0);
    const mx = Math.max(...r.map(i => i.v * scale));
    const mn = Math.min(...r.map(i => i.v * scale));
    return Math.max(side * side * mx / (s * s), s * s / (side * side * mn));
  };
  while (rest.length) {
    const next = row.concat([rest[0]]);
    if (!row.length || worst(next) <= worst(row)) { row = next; rest.shift(); } else break;
  }
  const s = row.reduce((a, i) => a + i.v * scale, 0);
  if (w >= h) {
    const cw = s / h;
    let cy = y;
    row.forEach(i => { const ch = i.v * scale / cw; out.push({ item: i.item, x, y: cy, w: cw, h: ch }); cy += ch; });
    squarify(rest, x + cw, y, w - cw, h, out);
  } else {
    const ch = s / w;
    let cx = x;
    row.forEach(i => { const cw = i.v * scale / ch; out.push({ item: i.item, x: cx, y, w: cw, h: ch }); cx += cw; });
    squarify(rest, x, y + ch, w, h - ch, out);
  }
}

const GS = 5, HEAD = 16;
const CJK_CHAR_RE = /[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]/;
const HK_SUFFIX_RE = /-(?:SW|WR|W|S|B|R)$/i;

function charUnits(text: string, forceLatin = false): number {
  if (forceLatin) return text.length * 0.62;
  let sum = 0;
  for (const ch of text) {
    sum += CJK_CHAR_RE.test(ch) ? 1 : 0.62;
  }
  return sum;
}

export function MapView({ groups, cap, picked, onPick, latin, loading = false }: {
  groups: MapGroup[];
  cap: number;
  picked: string | null;
  latin?: boolean;
  loading?: boolean;
  onPick: (stock: MapStock, industry: string) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<{ w: number; h: number } | null>(null);
  useLayoutEffect(() => {
    const element = box.current!;
    const measure = () => {
      const w = element.clientWidth;
      const h = element.clientHeight;
      if (w > 0 && h > 0) setSize({ w, h });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  if (!groups.length) {
    return <div className="mkb-map" ref={box}><TxEmpty title={loading ? t("Loading…") : t("No market map data stored yet")} /></div>;
  }

  const tiles: JSX.Element[] = [];
  if (size && size.w > 20 && size.h > 20) {
    const sections: Rect<MapGroup>[] = [];
    squarify(groups.map(g => ({ v: g.cap, item: g })), 0, 0, size.w + GS, size.h + GS, sections);
    for (const sec of sections) {
      const g = sec.item, x0 = Math.round(sec.x), y0 = Math.round(sec.y);
      const w = Math.round(sec.x + sec.w) - x0 - GS, h = Math.round(sec.y + sec.h) - y0 - GS;
      if (w < 8 || h < HEAD + 4) continue;
      const secUnits = charUnits(g.name, Boolean(latin));
      tiles.push(<div key={g.name} className="mkb-map-sec" title={g.name} style={{ left: x0, top: y0, width: w, height: HEAD }}>
        <span className="mkb-map-sec-name">{g.name}</span>
        {w > secUnits * 11 + 44 && <span className={`mkb-num ${dir(g.pct)}`}>{pct(g.pct)}</span>}
      </div>);
      const inner: Rect<MapStock>[] = [];
      squarify(g.stocks.map(s => ({ v: s.cap, item: s })), 0, 0, w + 1, h - HEAD + 1, inner);
      inner.forEach((k, index) => {
        const s = k.item, a = Math.round(k.x), c = Math.round(k.y);
        const tw = Math.round(k.x + k.w) - a - 1, th = Math.round(k.y + k.h) - c - 1;
        if (tw < 1 || th < 1) return;
        const rawName = (s.name || "").trim();
        const cleanName = rawName.replace(HK_SUFFIX_RE, "").trim() || rawName;
        const named = Boolean(rawName);
        let tileSize: "xs" | "2" | "3" | undefined;
        let wrapped = false;
        let ellipsis = false;
        let showPct = false;
        let labelNode: JSX.Element | null = null;

        if (named && tw >= 20 && th >= 13) {
          const uRaw = charUnits(rawName, Boolean(latin));
          const uClean = charUnits(cleanName, Boolean(latin));
          const hasCjk = !latin && CJK_CHAR_RE.test(cleanName);

          if (tw >= uRaw * 15 + 18 && th >= 58) {
            tileSize = "3";
            labelNode = <b>{rawName}</b>;
            showPct = true;
          } else if (tw >= uRaw * 13 + 10 && th >= 40) {
            tileSize = "2";
            labelNode = <b>{rawName}</b>;
            showPct = true;
          } else if (tw >= Math.max(uClean * 10.5 + 5, 44) && th >= 28) {
            labelNode = <b>{cleanName}</b>;
            showPct = true;
          } else if (tw >= uClean * 10.5 + 5 && th >= 14) {
            labelNode = <b>{cleanName}</b>;
          } else if (tw >= uClean * 8.8 + 4 && th >= 13) {
            tileSize = "xs";
            labelNode = <b>{cleanName}</b>;
            showPct = th >= 26 && tw >= 40;
          } else if (hasCjk && cleanName.length >= 3 && th >= 24) {
            const half = Math.ceil(cleanName.length / 2);
            const l1 = cleanName.slice(0, half);
            const l2 = cleanName.slice(half);
            const maxLineU = Math.max(charUnits(l1), charUnits(l2));
            if (tw >= Math.max(maxLineU * 9.5 + 4, 22)) {
              tileSize = "xs";
              wrapped = true;
              labelNode = <b>{l1}<br />{l2}</b>;
              showPct = tw >= 44 && th >= 38;
            }
          }

          if (!labelNode && ((tw >= 26 && th >= 14) || (tw >= 20 && th >= 13 && cleanName.length <= 4))) {
            tileSize = "xs";
            ellipsis = true;
            labelNode = <b>{cleanName}</b>;
          }
        }

        const active = named && (picked === s.code || picked === s.name || (s.instrumentId && picked === s.instrumentId));
        tiles.push(<div key={`${g.name}-${index}`} className="mkb-tile" data-s={tileSize}
          data-wrap={wrapped ? "" : undefined} data-ellipsis={ellipsis ? "" : undefined} data-on={active ? "" : undefined}
          role={named ? "button" : undefined} tabIndex={named ? 0 : undefined} title={`${rawName || g.name}  ${pct(s.pct)}`}
          style={{ left: x0 + a, top: y0 + HEAD + c, width: tw, height: th, background: heat(s.pct, cap) }}
          onClick={named ? () => onPick(s, g.name) : undefined}
          onKeyDown={named ? event => { if (event.key === "Enter") onPick(s, g.name); } : undefined}>
          {labelNode}
          {showPct && <span>{pct(s.pct)}</span>}
        </div>);
      });
    }
  }
  return <div className="mkb-map" ref={box}>{tiles}</div>;
}
