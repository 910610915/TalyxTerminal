import { describe, expect, it } from "vitest";
import { buildWorkspaceDragGeometry, compactCutouts, sameDragGeometry } from "./workspaceDragProxy";

describe("workspaceDragProxy geometry helpers", () => {
  it("translates iframe bar and no-drag controls into top-window coordinates with outward pixel rounding", () => {
    const geometry = buildWorkspaceDragGeometry(
      { left: 0, top: 0, width: 1280, height: 800 },
      { left: 0, top: 0, right: 1280, bottom: 48, width: 1280, height: 48 },
      [
        // Top 4px unmaximized resize strip
        { left: 0, top: 0, right: 1280, bottom: 4, width: 1280, height: 4 },
        // Logo trigger with subpixel bounds under DPI/layout zoom
        { left: 10.4, top: 10.2, right: 38.4, bottom: 38.2, width: 28, height: 28 },
        // Workspace pill capsule
        { left: 50.2, top: 8.1, right: 240.6, bottom: 40.3, width: 190.4, height: 32.2 },
        // Nested button strictly inside the capsule (must be dropped by compactCutouts)
        { left: 56, top: 10, right: 140, bottom: 38, width: 84, height: 28 },
        // Right bar end
        { left: 1050.3, top: 0, right: 1280, bottom: 48, width: 229.7, height: 48 },
      ],
    );

    expect(geometry).toEqual({
      bar: { left: 0, top: 0, width: 1280, height: 48 },
      cutouts: [
        { left: 0, top: 0, width: 1280, height: 4 },
        { left: 10, top: 10, width: 29, height: 29 },
        { left: 50, top: 8, width: 191, height: 33 },
        { left: 1050, top: 0, width: 230, height: 48 },
      ],
    });
  });

  it("clamps cutouts to bar bounds and returns null when frame or bar is collapsed", () => {
    expect(buildWorkspaceDragGeometry(
      { left: 0, top: 0, width: 0, height: 800 },
      { left: 0, top: 0, right: 1280, bottom: 48, width: 1280, height: 48 },
      [],
    )).toBeNull();

    const clamped = buildWorkspaceDragGeometry(
      { left: 10, top: 20, width: 1000, height: 600 },
      { left: 0, top: 0, right: 1000, bottom: 48, width: 1000, height: 48 },
      [
        { left: -5, top: -2, right: 40, bottom: 60, width: 45, height: 62 },
        { left: 200, top: 10, right: 200, bottom: 30, width: 0, height: 20 },
      ],
    );
    expect(clamped).toEqual({
      bar: { left: 10, top: 20, width: 1000, height: 48 },
      cutouts: [{ left: 10, top: 20, width: 40, height: 48 }],
    });
  });

  it("compacts contained cutouts regardless of input order and compares geometry equality", () => {
    const compacted = compactCutouts([
      { left: 60, top: 12, width: 50, height: 24 },
      { left: 50, top: 8, width: 150, height: 32 },
      { left: 50, top: 8, width: 150, height: 32 },
    ]);
    expect(compacted).toEqual([{ left: 50, top: 8, width: 150, height: 32 }]);

    const a = { bar: { left: 0, top: 0, width: 1000, height: 48 }, cutouts: compacted };
    const b = { bar: { left: 0, top: 0, width: 1000, height: 48 }, cutouts: [{ left: 50, top: 8, width: 150, height: 32 }] };
    const c = { bar: { left: 0, top: 0, width: 1000, height: 48 }, cutouts: [{ left: 51, top: 8, width: 150, height: 32 }] };
    expect(sameDragGeometry(a, b)).toBe(true);
    expect(sameDragGeometry(a, c)).toBe(false);
    expect(sameDragGeometry(a, null)).toBe(false);
    expect(sameDragGeometry(null, null)).toBe(true);
  });
});
