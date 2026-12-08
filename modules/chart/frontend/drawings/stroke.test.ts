import { describe, expect, it } from "vitest";
import { extendStroke, MAX_STROKE_POINTS, MIN_STROKE_STEP } from "./stroke";

describe("freehand stroke sampling", () => {
  it("returns the same array when a sample is closer than MIN_STROKE_STEP, and appends beyond it", () => {
    const initial = [{ x: 10, y: 10 }];
    const ignored = extendStroke(initial, { x: 10.5, y: 10.5 });
    expect(ignored).toBe(initial);
    expect(ignored).toHaveLength(1);

    const extended = extendStroke(initial, { x: 10 + MIN_STROKE_STEP + 1, y: 10 });
    expect(extended).not.toBe(initial);
    expect(extended).toHaveLength(2);
  });

  it("caps strokes at MAX_STROKE_POINTS", () => {
    const full = Array.from({ length: MAX_STROKE_POINTS }, (_, i) => ({ x: i * 5, y: 0 }));
    const result = extendStroke(full, { x: MAX_STROKE_POINTS * 5 + 10, y: 0 });
    expect(result).toBe(full);
    expect(result).toHaveLength(MAX_STROKE_POINTS);
  });
});
