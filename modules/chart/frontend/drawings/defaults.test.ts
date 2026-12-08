import { describe, expect, it } from "vitest";
import {
  drawingDefaults,
  factoryDrawingDefaults,
  hasDrawingDefaults,
  withDrawingDefaults,
  withoutDrawingDefaults,
} from "./defaults";

describe("drawing defaults", () => {
  it("does not bake frozen hex colors into volume_profile factory defaults", () => {
    const vp = factoryDrawingDefaults("volume_profile");
    expect(vp.settings.volumeProfileUpColor).toBeUndefined();
    expect(vp.settings.volumeProfileDownColor).toBeUndefined();
    expect(vp.settings.volumeProfilePocColor).toBeUndefined();
    expect(vp.settings.volumeProfileBins).toBe(24);
    expect(vp.settings.volumeProfileValueArea).toBe(70);
  });

  it("persists per-tool style/settings in display.drawingDefaults and restores cleanly", () => {
    const saved = withDrawingDefaults(undefined, "long_position", {
      style: { color: "var(--tx-up)" },
      settings: { textPosition: "left", showBorder: false, showCost: false },
    });
    const display = { drawingDefaults: saved };
    expect(hasDrawingDefaults(display, "long_position")).toBe(true);
    expect(hasDrawingDefaults(display, "trendline")).toBe(false);
    expect(drawingDefaults(display).long_position).toEqual({
      style: { color: "var(--tx-up)" },
      settings: { textPosition: "left", showBorder: false, showCost: false },
    });
    const cleared = withoutDrawingDefaults(display, "long_position");
    expect(cleared).toEqual({});
    expect(hasDrawingDefaults({ drawingDefaults: cleared }, "long_position")).toBe(false);
  });

  it("handles malformed display.drawingDefaults safely", () => {
    const display = { drawingDefaults: "corrupt" as unknown as Record<string, unknown> };
    expect(hasDrawingDefaults(display, "trendline")).toBe(false);
    expect(drawingDefaults(display).line_brush.style.lineWidth).toBe(2);
  });
});
