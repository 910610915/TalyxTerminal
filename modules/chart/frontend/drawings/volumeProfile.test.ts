import { describe, expect, it } from "vitest";
import {
  buildVolumeProfile,
  defaultVolumeProfileDownColor,
  defaultVolumeProfilePocColor,
  defaultVolumeProfileUpColor,
  MAX_VOLUME_PROFILE_BINS,
  volumeProfilePocPrice,
} from "./volumeProfile";
import type { GeometryBar, OverlayPoint } from "./types";

const rangePoints: OverlayPoint[] = [
  { timestamp: 1_000, value: 100 },
  { timestamp: 3_000, value: 110 },
];

const sampleBars: GeometryBar[] = [
  { time: 1_000, open: 100, high: 106, low: 98, close: 104, volume: 100 },
  { time: 2_000, open: 104, high: 110, low: 102, close: 108, volume: 200 },
  { time: 3_000, open: 108, high: 112, low: 100, close: 102, volume: 150 },
];

describe("volumeProfile", () => {
  it("computes bins, POC, and value area across the selected time range", () => {
    const profile = buildVolumeProfile(rangePoints, sampleBars, { volumeProfileBins: 8, volumeProfileValueArea: 70 });
    expect(profile).not.toBeNull();
    expect(profile!.bins).toHaveLength(8);
    expect(profile!.totalVolume).toBeCloseTo(450, 6);
    expect(profile!.pocIndex).toBeGreaterThanOrEqual(0);
    expect(profile!.pocPrice).toBeGreaterThanOrEqual(98);
    expect(profile!.pocPrice).toBeLessThanOrEqual(112);
    expect(profile!.valueAreaLow).toBeLessThanOrEqual(profile!.pocPrice);
    expect(profile!.valueAreaHigh).toBeGreaterThanOrEqual(profile!.pocPrice);
    expect(volumeProfilePocPrice(rangePoints, sampleBars, { volumeProfileBins: 8 })).toBeCloseTo(profile!.pocPrice, 6);
  });

  it("caps bin count at MAX_VOLUME_PROFILE_BINS (500) to protect 60fps canvas rendering", () => {
    expect(MAX_VOLUME_PROFILE_BINS).toBe(500);
    const profile = buildVolumeProfile(rangePoints, sampleBars, { volumeProfileBins: 10_000, volumeProfileValueArea: 70 });
    expect(profile).not.toBeNull();
    expect(profile!.bins).toHaveLength(500);
  });

  it("handles flat bars (high === low) without division by zero", () => {
    const flat: GeometryBar[] = [
      { time: 1_000, open: 50, high: 50, low: 50, close: 50, volume: 40 },
      { time: 2_000, open: 50, high: 50, low: 50, close: 50, volume: 60 },
    ];
    const profile = buildVolumeProfile(
      [{ timestamp: 1_000, value: 50 }, { timestamp: 2_000, value: 50 }],
      flat,
      { volumeProfileBins: 12, volumeProfileValueArea: 70 },
    );
    expect(profile).not.toBeNull();
    expect(profile!.bins).toHaveLength(1);
    expect(profile!.totalVolume).toBeCloseTo(100, 6);
    expect(profile!.pocPrice).toBe(50);
  });

  it("resolves default colors lazily from CSS tokens at render time", () => {
    expect(typeof defaultVolumeProfileUpColor()).toBe("string");
    expect(typeof defaultVolumeProfileDownColor()).toBe("string");
    expect(typeof defaultVolumeProfilePocColor()).toBe("string");
  });
});
