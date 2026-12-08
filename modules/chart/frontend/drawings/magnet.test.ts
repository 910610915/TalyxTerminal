import { describe, expect, it } from "vitest";
import { clampMagnetRange, DEFAULT_STRONG_RANGE, DEFAULT_WEAK_RANGE, magnetRange, magnetSnap, MAX_MAGNET_RANGE } from "./magnet";

describe("magnet", () => {
  it("clamps magnet ranges to [0, 500] and refuses NaN/Infinity", () => {
    expect(DEFAULT_WEAK_RANGE).toBe(30);
    expect(DEFAULT_STRONG_RANGE).toBe(120);
    expect(MAX_MAGNET_RANGE).toBe(500);
    expect(clampMagnetRange(-10)).toBe(0);
    expect(clampMagnetRange(25.6)).toBe(26);
    expect(clampMagnetRange(999)).toBe(500);
    expect(clampMagnetRange(Number.NaN)).toBeNull();
    expect(clampMagnetRange(Number.POSITIVE_INFINITY)).toBeNull();
  });

  it("keeps strong range >= weak range", () => {
    expect(magnetRange("off", 30, 120)).toBe(0);
    expect(magnetRange("weak", 40, 120)).toBe(40);
    expect(magnetRange("strong", 150, 100)).toBe(150);
  });

  it("returns null from magnetSnap when pointer is outside range so preview ring does not draw", () => {
    const ohlc = [100, 110, 90, 105];
    const toY = (price: number) => 200 - price; // 100 -> 100, 110 -> 90, 90 -> 110, 105 -> 95
    expect(magnetSnap(ohlc, 92, toY, 10)).toBe(110);
    expect(magnetSnap(ohlc, 40, toY, 10)).toBeNull();
    expect(magnetSnap(ohlc, 96, toY, 10)).toBe(105);
  });
});
