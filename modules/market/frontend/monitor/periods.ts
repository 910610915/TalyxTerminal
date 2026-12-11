import type { Bar } from "./types";

export const periods = [0, 1, 5, 15, 30, 60] as const;
export type Period = typeof periods[number];

// Input timestamps are minute opens. Anchor each session independently, even with gaps.
export function aggregate(rows: Bar[], period: Period): Bar[] {
  if (period <= 1) return rows;
  const out: Bar[] = [];
  for (const [ms, open, high, low, close, volume] of rows) {
    const minute = Math.floor(ms / 60000);
    const local = (minute + 480) % 1440;
    const anchor = local >= 780 ? 780 : 570;
    const start = (minute - (local - anchor) % period) * 60000;
    const last = out.at(-1);
    if (!last || last[0] !== start) {
      out.push([start, open, high, low, close, volume]);
    } else {
      last[2] = Math.max(last[2], high);
      last[3] = Math.min(last[3], low);
      last[4] = close;
      last[5] += volume;
    }
  }
  return out;
}
