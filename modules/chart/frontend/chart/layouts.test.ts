import { afterEach, describe, expect, it } from "vitest";
import {
  ARRANGEMENTS,
  GRID_GAP_PX,
  MIN_GRID_COL_PX,
  MIN_GRID_ROW_PX,
  arrangement,
  computeResizedWeights,
  dividerOffsetsFraction,
  dividerPositionCss,
  dividerSegments,
  gridTemplateForWeights,
  normalizeWeights,
  parseGridArea,
  trackSpanInsetsCss,
  validTrackWeights,
} from "./layouts";
import {
  onlyActiveChanged,
  setLayout,
  store,
  withLayoutDefaults,
  type Layout,
} from "../store";
import { arrange } from "../panel/LayoutMenu";

describe("F2: multi-chart grid track layout math and persistence", () => {
  afterEach(() => {
    store.setState({ layouts: {}, charts: {} });
  });

  it("declares valid cols and rowsCount on every arrangement template (1..8 charts)", () => {
    expect(ARRANGEMENTS).toHaveLength(23);
    for (const item of ARRANGEMENTS) {
      expect(item.cols).toBeGreaterThanOrEqual(1);
      expect(item.rowsCount).toBeGreaterThanOrEqual(1);
      expect(item.areas).toHaveLength(item.count);
      expect(item.columns).toBe(`repeat(${item.cols}, minmax(0, 1fr))`);
      expect(item.rows).toBe(`repeat(${item.rowsCount}, minmax(0, 1fr))`);
      expect(arrangement(item.id)).toBe(item);
    }
  });

  it("validates, normalizes, and formats grid-template tracks", () => {
    expect(validTrackWeights([1.5, 0.5], 2)).toEqual([1.5, 0.5]);
    expect(validTrackWeights([1], 1)).toBeUndefined();
    expect(validTrackWeights([1, 2, 3], 2)).toBeUndefined();
    expect(validTrackWeights([1, 0], 2)).toBeUndefined();
    expect(validTrackWeights([1, -0.5], 2)).toBeUndefined();
    expect(validTrackWeights([1, Number.NaN], 2)).toBeUndefined();
    expect(validTrackWeights("bad", 2)).toBeUndefined();

    expect(normalizeWeights(undefined, 3)).toEqual([1, 1, 1]);
    expect(normalizeWeights([3, 1], 2)).toEqual([1.5, 0.5]);
    expect(gridTemplateForWeights(2, undefined)).toBe("repeat(2, minmax(0, 1fr))");
    expect(gridTemplateForWeights(2, [1.4, 0.6])).toBe("minmax(0, 1.4fr) minmax(0, 0.6fr)");
  });

  it("computes divider fractions, exact hairline-centered CSS offsets, and non-overlapping asymmetric segments", () => {
    expect(dividerOffsetsFraction([1])).toEqual([]);
    expect(dividerOffsetsFraction([1.5, 0.5])).toEqual([0.75]);
    expect(dividerOffsetsFraction([1, 2, 1])).toEqual([0.25, 0.75]);
    expect(dividerPositionCss(0, 0.5, 2, GRID_GAP_PX)).toBe("calc((100% - 1px) * 0.5 + 0.5px)");
    expect(dividerPositionCss(1, 0.75, 3, 1)).toBe("calc((100% - 2px) * 0.75 + 1.5px)");

    // Asymmetric 3l: left cell spans rows 0..2, so row divider 0 only spans column 1 (never crosses left cell).
    expect(dividerSegments(arrangement("3l"))).toEqual([
      { axis: "col", trackIndex: 0, spanStart: 0, spanEnd: 2 },
      { axis: "row", trackIndex: 0, spanStart: 1, spanEnd: 2 },
    ]);
    // Asymmetric 5: top-right cell spans cols 1..3, so col divider 1 only spans row 1 (bottom row),
    // while col divider 0 spans rows 0..2 (shared track).
    expect(dividerSegments(arrangement("5"))).toEqual([
      { axis: "col", trackIndex: 0, spanStart: 0, spanEnd: 2 },
      { axis: "col", trackIndex: 1, spanStart: 1, spanEnd: 2 },
      { axis: "row", trackIndex: 0, spanStart: 0, spanEnd: 3 },
    ]);
    // Asymmetric 7: left cell spans rows 0..2, so row divider 0 only spans columns 1..4.
    expect(dividerSegments(arrangement("7"))).toEqual([
      { axis: "col", trackIndex: 0, spanStart: 0, spanEnd: 2 },
      { axis: "col", trackIndex: 1, spanStart: 0, spanEnd: 2 },
      { axis: "col", trackIndex: 2, spanStart: 0, spanEnd: 2 },
      { axis: "row", trackIndex: 0, spanStart: 1, spanEnd: 4 },
    ]);
    // Invariant across ALL 23 arrangements: no divider segment ever passes through the interior of any chart cell!
    for (const item of ARRANGEMENTS) {
      const cells = item.areas.map(parseGridArea);
      for (const seg of dividerSegments(item)) {
        for (const cell of cells) {
          if (seg.axis === "col") {
            const cutsCol = cell.colStart <= seg.trackIndex && cell.colEnd > seg.trackIndex + 1;
            const overlapsRow = Math.max(cell.rowStart, seg.spanStart) < Math.min(cell.rowEnd, seg.spanEnd);
            expect(cutsCol && overlapsRow).toBe(false);
          } else {
            const cutsRow = cell.rowStart <= seg.trackIndex && cell.rowEnd > seg.trackIndex + 1;
            const overlapsCol = Math.max(cell.colStart, seg.spanStart) < Math.min(cell.colEnd, seg.spanEnd);
            expect(cutsRow && overlapsCol).toBe(false);
          }
        }
      }
    }
    // Inset math aligns cleanly on gap centerlines for both equal and custom weights.
    expect(trackSpanInsetsCss(0, 2, [1, 1], 1)).toEqual({ start: "0px", end: "0px" });
    expect(trackSpanInsetsCss(1, 2, [1.5, 0.5], 1)).toEqual({
      start: "calc((100% - 1px) * 0.75 + 0.5px)",
      end: "0px",
    });
    expect(trackSpanInsetsCss(0, 1, [1.5, 0.5], 1)).toEqual({
      start: "0px",
      end: "calc((100% - 1px) * 0.25 + 0.5px)",
    });
  });

  it("resizes adjacent tracks while clamping to MIN_GRID_COL_PX / MIN_GRID_ROW_PX and narrow viewports", () => {
    // 2-column 1001px container -> 1000px available -> 500px each initially.
    const moved = computeResizedWeights({
      weights: [1, 1],
      trackIndex: 0,
      deltaPx: 200,
      containerSizePx: 1001,
      minCellPx: MIN_GRID_COL_PX,
    });
    expect(moved[0]).toBeCloseTo(1.4, 3);
    expect(moved[1]).toBeCloseTo(0.6, 3);

    // Dragging past extreme right clamps right column to MIN_GRID_COL_PX (120px).
    const clampedRight = computeResizedWeights({
      weights: [1, 1],
      trackIndex: 0,
      deltaPx: 900,
      containerSizePx: 1001,
      minCellPx: MIN_GRID_COL_PX,
    });
    expect((clampedRight[1] / 2) * 1000).toBeCloseTo(MIN_GRID_COL_PX, 1);
    expect((clampedRight[0] / 2) * 1000).toBeCloseTo(1000 - MIN_GRID_COL_PX, 1);

    // 3-row 602px container (600px available) dragging divider 1 up clamps middle row to MIN_GRID_ROW_PX (100px)
    // while leaving row 0 untouched.
    const rowClamped = computeResizedWeights({
      weights: [1, 1, 1],
      trackIndex: 1,
      deltaPx: -180,
      containerSizePx: 602,
      minCellPx: MIN_GRID_ROW_PX,
    });
    expect(rowClamped[0]).toBeCloseTo(1, 3);
    expect((rowClamped[1] / 3) * 600).toBeCloseTo(MIN_GRID_ROW_PX, 1);
    expect((rowClamped[2] / 3) * 600).toBeCloseTo(300, 1);

    // Narrow viewport (181px total -> 180px available, pairPx = 180 < 2 * 120): clamps gracefully to pairPx / 2.
    const narrow = computeResizedWeights({
      weights: [1, 1],
      trackIndex: 0,
      deltaPx: 80,
      containerSizePx: 181,
      minCellPx: MIN_GRID_COL_PX,
    });
    expect(narrow[0]).toBeCloseTo(1, 3);
    expect(narrow[1]).toBeCloseTo(1, 3);
  });

  it("stays 100% backward-compatible with version 1 layouts and rejects malformed persisted weights", () => {
    const legacyV1 = {
      version: 1 as const,
      arrangement: "4",
      charts: ["c1", "c2", "c3", "c4"],
      active: "c1",
      sync: { crosshair: true, time: false, interval: false, symbol: false, drawings: false, replay: false },
    };
    const migrated = withLayoutDefaults(legacyV1);
    expect(migrated.version).toBe(1);
    expect(migrated.colWeights).toBeUndefined();
    expect(migrated.rowWeights).toBeUndefined();

    const withValid = withLayoutDefaults({ ...legacyV1, colWeights: [1.3, 0.7], rowWeights: [0.8, 1.2] });
    expect(withValid.colWeights).toEqual([1.3, 0.7]);
    expect(withValid.rowWeights).toEqual([0.8, 1.2]);

    // Wrong length or non-positive weights are stripped rather than crashing the grid.
    const malformed = withLayoutDefaults({ ...legacyV1, colWeights: [1, 2, 3], rowWeights: [1, 0] });
    expect(malformed.colWeights).toBeUndefined();
    expect(malformed.rowWeights).toBeUndefined();
  });

  it("marks layout dirty in onlyActiveChanged when colWeights or rowWeights change", () => {
    const base: Layout = withLayoutDefaults({
      version: 1,
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      sync: { crosshair: true, time: false, interval: false, symbol: false, drawings: false, replay: false },
    });
    expect(onlyActiveChanged(base, { ...base, active: "c2" })).toBe(true);
    expect(onlyActiveChanged(base, { ...base, colWeights: [1.4, 0.6] })).toBe(false);
    expect(onlyActiveChanged({ ...base, colWeights: [1.4, 0.6] }, { ...base, colWeights: [1.2, 0.8] })).toBe(false);
    expect(onlyActiveChanged({ ...base, colWeights: [1.4, 0.6] }, base)).toBe(false);
  });

  it("resets colWeights and rowWeights when switching to a different arrangement template", async () => {
    const current: Layout = withLayoutDefaults({
      version: 1,
      arrangement: "2h",
      charts: ["c1", "c2"],
      active: "c1",
      colWeights: [1.5, 0.5],
      sync: { crosshair: true, time: false, interval: false, symbol: false, drawings: false, replay: false },
    });
    store.setState({ layouts: { p1: current }, charts: {} });
    const ctx = {} as Parameters<typeof arrange>[0];

    // Same-arrangement arrange preserves custom weights.
    await arrange(ctx, "p1", arrangement("2h"));
    expect(store.getState().layouts.p1.colWeights).toEqual([1.5, 0.5]);

    // Switching to a different arrangement (2h -> 2v, same chart count = 2) resets colWeights/rowWeights.
    await arrange(ctx, "p1", arrangement("2v"));
    expect(store.getState().layouts.p1.arrangement).toBe("2v");
    expect(store.getState().layouts.p1.colWeights).toBeUndefined();
    expect(store.getState().layouts.p1.rowWeights).toBeUndefined();

    // setLayout preserves weights on active focus change.
    store.setState({ layouts: { p1: current } });
    setLayout("p1", value => ({ ...value, active: "c2" }));
    expect(store.getState().layouts.p1.colWeights).toEqual([1.5, 0.5]);
  });
});
