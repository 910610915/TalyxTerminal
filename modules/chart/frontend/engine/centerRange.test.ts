import { describe, expect, it } from "vitest";
import { centeredRange, researchRange } from "./chartViewNavigation";

describe("researchRange", () => {
  it("leaves both edge labels readable on short and decade-long runs", () => {
    for (const count of [1, 30, 2430]) {
      const range = researchRange(0, count - 1, 800);
      const spacing = 800 / (range.to - range.from + 1);
      expect(-range.from * spacing).toBeCloseTo(80);
      expect((range.to - count + 1) * spacing).toBeCloseTo(26);
    }
  });
});

describe("centeredRange", () => {
  it("centers on the target bar preserving visible width in normal history", () => {
    expect(centeredRange(500, { from: 400, to: 600 }, 1000)).toEqual({ from: 400, to: 600 });
    expect(centeredRange(300, { from: 400, to: 600 }, 1000)).toEqual({ from: 200, to: 400 });
  });

  it("clamps from to 0 when centering near the oldest bar", () => {
    expect(centeredRange(20, { from: 100, to: 300 }, 1000)).toEqual({ from: 0, to: 200 });
  });

  it("clamps the right edge on short history (1m -> 1w) instead of pushing dozens of empty future bars", () => {
    // 40 weekly bars available, previous 1m view showed 200 bars wide.
    const range = centeredRange(35, { from: 0, to: 200 }, 40);
    expect(range.from).toBe(0);
    expect(range.to).toBe(45); // last=39 + floor(40*0.15)=6
  });
});
