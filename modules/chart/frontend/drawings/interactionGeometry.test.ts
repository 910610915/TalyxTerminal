import { describe, expect, it } from "vitest";

import {
  hitTestOverlayInteractionSurface,
  overlayControlHandles,
  positionEdgeSegments,
  positionPixels,
} from "./interactionGeometry";

describe("one-click position", () => {
  it("puts a long's target above and stop below the entry, a tenth of the pane away, 20 bars to the right", () => {
    expect(positionPixels("long_position", { x: 100, y: 300 }, 500, 6)).toEqual([{ x: 220, y: 250 }, { x: 220, y: 350 }]);
  });

  it("puts a short's target below and stop above", () => {
    expect(positionPixels("short_position", { x: 100, y: 300 }, 500, 6)).toEqual([{ x: 220, y: 350 }, { x: 220, y: 250 }]);
  });

  it("follows the chart in view: a taller pane and wider bars move them further", () => {
    expect(positionPixels("long_position", { x: 0, y: 400 }, 800, 12)).toEqual([{ x: 240, y: 320 }, { x: 240, y: 480 }]);
  });

  it("keeps at least 120px width when zoomed far out, capped at paneWidth/3 on narrow panes", () => {
    expect(positionPixels("long_position", { x: 10, y: 200 }, 500, 2, 900)).toEqual([{ x: 130, y: 150 }, { x: 130, y: 250 }]);
    expect(positionPixels("long_position", { x: 10, y: 200 }, 500, 2, 240)).toEqual([{ x: 90, y: 150 }, { x: 90, y: 250 }]);
  });
});

describe("position 5-edge handles and trailing-stop bounds", () => {
  it("exposes top, bottom, entry, left, and right handles including independent entry drag", () => {
    const handles = overlayControlHandles("long_position", [{ x: 100, y: 150 }, { x: 220, y: 100 }, { x: 220, y: 200 }]);
    const edges = handles.filter(h => h.edge !== undefined);
    expect(edges.map(h => h.edge)).toEqual(["top", "bottom", "entry", "left", "right"]);
    const entry = edges.find(h => h.edge === "entry")!;
    expect(entry.point).toEqual({ x: 160, y: 150 });
  });

  it("includes entry.y in vertical left/right bounds when a trailing stop moves into profit", () => {
    // Long position: entry y=200 (price 100), target y=100 (price 120), trailing stop y=150 (price 110, above entry).
    const segments = positionEdgeSegments([{ x: 100, y: 200 }, { x: 240, y: 100 }, { x: 240, y: 150 }])!;
    expect(segments.left).toEqual([{ x: 100, y: 100 }, { x: 100, y: 200 }]);
    expect(segments.right).toEqual([{ x: 240, y: 100 }, { x: 240, y: 200 }]);
    expect(segments.entry).toEqual([{ x: 100, y: 200 }, { x: 240, y: 200 }]);
  });
});

describe("O(1) hitRegions fast path", () => {
  it("tests compact hitRegions without scanning large figures arrays", () => {
    const poisonFigures = new Proxy([] as never[], {
      get(_target, prop) {
        if (prop === "length" || prop === Symbol.iterator) {
          throw new Error("figures should not be scanned when hitRegions is provided");
        }
        return undefined;
      },
    });
    const hit = hitTestOverlayInteractionSurface(
      {
        type: "volume_profile",
        figures: poisonFigures,
        handles: [],
        tolerance: 5,
        hitRegions: [{ minX: 20, minY: 40, maxX: 120, maxY: 160, figureKey: "volume_profile:bins" }],
      },
      { x: 60, y: 100 },
    );
    expect(hit).toEqual({ kind: "geometry", geometry: { figureIndex: 0, figureKey: "volume_profile:bins", distance: 0 } });

    const miss = hitTestOverlayInteractionSurface(
      {
        type: "volume_profile",
        figures: poisonFigures,
        handles: [],
        tolerance: 5,
        hitRegions: [{ minX: 20, minY: 40, maxX: 120, maxY: 160, figureKey: "volume_profile:bins" }],
      },
      { x: 200, y: 200 },
    );
    expect(miss).toBeNull();
  });
});
