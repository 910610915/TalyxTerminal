import { describe, expect, it } from "vitest";
import { aggregate } from "./periods";
import type { Bar } from "./types";

const open = Date.parse("2026-12-10T09:30:00+08:00");
const bar = (m: number): Bar => [open + m * 60000, 10, 12, 9, 11, 100];
describe("intraday period selection", () => {
  it("keeps the two trading sessions separate at every supported interval", () => {
    const day = Array.from({length: 240}, (_, i) => bar(i < 120 ? i : i + 90));
    expect(aggregate(day, 0)).toBe(day);
    expect(aggregate(day, 1)).toBe(day);
    for (const n of [5, 15, 30, 60] as const) {
      const bars = aggregate(day, n);
      expect(bars).toHaveLength(240 / n);
      expect(bars[120 / n][0]).toBe(bar(210)[0]);
      expect(bars.every(b => b[5] === n * 100)).toBe(true);
    }
  });

  it("aligns gaps, partial bars and new days by time without modifying one-minute data", () => {
    const rows: Bar[] = [bar(1), [bar(4)[0], 11, 14, 8, 13, 250], bar(5), bar(119), bar(211), bar(1440)];
    const original = structuredClone(rows);
    expect(aggregate(rows, 5)).toEqual([
      [open, 10, 14, 8, 13, 350], bar(5), bar(115), bar(210), bar(1440),
    ]);
    expect(rows).toEqual(original);
  });
});
