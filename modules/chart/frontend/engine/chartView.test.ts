import { afterEach, describe, expect, it, vi } from "vitest";
import { LineStyle } from "lightweight-charts";
import { BrokenLineSeries, areAdjacentBrokenPoints, safeBarX, type BrokenLinePoint } from "./brokenLine";
import { ChartView, chartWindowMoveAction, clampNonNegativeScaleMargins, shouldRestoreNormalBarSpacing } from "./ChartView";
import { buildChartOptions, MAIN_SCALE_MARGINS } from "./chartViewScale";
import { ChartNavigationController } from "./chartViewNavigation";
import { onScreen } from "./drawingLayer";
import { HlcAreaSeries } from "./hlcArea";
import { CHART_TYPES, mainPoint } from "./mainSeries";
import type { ChartColors } from "./theme";
import { TimeMap } from "./timeMap";
import { CHART_TYPE_NAMES } from "../panel/ChartTypeMenu";

function fakeCanvasCtx() {
  const ops: { op: string; args: unknown[] }[] = [];
  const ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    lineJoin: "miter",
    lineCap: "butt",
    save: () => ops.push({ op: "save", args: [] }),
    restore: () => ops.push({ op: "restore", args: [] }),
    beginPath: () => ops.push({ op: "beginPath", args: [] }),
    closePath: () => ops.push({ op: "closePath", args: [] }),
    moveTo: (x: number, y: number) => ops.push({ op: "moveTo", args: [x, y] }),
    lineTo: (x: number, y: number) => ops.push({ op: "lineTo", args: [x, y] }),
    fill: () => ops.push({ op: "fill", args: [ctx.fillStyle] }),
    stroke: () => ops.push({ op: "stroke", args: [ctx.strokeStyle] }),
    setLineDash: (d: number[]) => ops.push({ op: "setLineDash", args: [d] }),
  };
  return { ctx: ctx as unknown as CanvasRenderingContext2D, ops };
}

function fakeBitmapTarget(ctx: CanvasRenderingContext2D, width = 400, height = 200) {
  return {
    useBitmapCoordinateSpace: (fn: (scope: { context: CanvasRenderingContext2D; horizontalPixelRatio: number; verticalPixelRatio: number; bitmapSize: { width: number; height: number } }) => void) =>
      fn({ context: ctx, horizontalPixelRatio: 1, verticalPixelRatio: 1, bitmapSize: { width, height } }),
    useMediaCoordinateSpace: (fn: (scope: { context: CanvasRenderingContext2D; mediaSize: { width: number; height: number } }) => void) =>
      fn({ context: ctx, mediaSize: { width, height } }),
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ChartView navigation, barcolor, scale margins, and custom series", () => {
  it("ChartNavigationController reports isAwayFromLatest, emits interactive on resetView(true), and preserves interactive across placing", () => {
    const rafs: (() => void)[] = [];
    vi.stubGlobal("requestAnimationFrame", (cb: () => void) => { rafs.push(cb); return rafs.length; });
    vi.stubGlobal("cancelAnimationFrame", () => undefined);

    let currentRange = { from: 0, to: 105 };
    const rangeCbs: ((r: { from: number; to: number } | null) => void)[] = [];
    const timeScale = {
      getVisibleLogicalRange: () => currentRange,
      setVisibleLogicalRange: (next: { from: number; to: number }) => {
        currentRange = next;
        for (const cb of rangeCbs) cb(currentRange);
      },
      subscribeVisibleLogicalRangeChange: (cb: (r: { from: number; to: number } | null) => void) => rangeCbs.push(cb),
      unsubscribeVisibleLogicalRangeChange: () => undefined,
      options: () => ({ barSpacing: 8 }),
      applyOptions: () => undefined,
      width: () => 800,
    };
    const chart = {
      timeScale: () => timeScale,
      subscribeCrosshairMove: () => undefined,
      unsubscribeCrosshairMove: () => undefined,
    };
    const bars = {
      time: Array.from({ length: 100 }, (_, i) => (i + 1) * 60_000),
      closeTime: Array.from({ length: 100 }, (_, i) => (i + 2) * 60_000),
      open: Array(100).fill(10), high: Array(100).fill(12), low: Array(100).fill(9), close: Array(100).fill(11), volume: Array(100).fill(1),
    };
    const timeMap = new TimeMap(bars, { kind: "continuous", step: 60_000 });
    const element = { addEventListener: () => undefined, removeEventListener: () => undefined, clientWidth: 800 } as unknown as HTMLElement;
    const nav = new ChartNavigationController({
      element, chart: chart as never, getMain: () => ({} as never), getBars: () => bars,
      getTimeMap: () => timeMap, getType: () => "candles", getBox: () => null, getApplied: () => 100,
      getPricePaneHeight: () => 200, setAutoScale: () => undefined,
    });

    expect(nav.isAwayFromLatest()).toBe(false);
    currentRange = { from: 10, to: 50 };
    expect(nav.isAwayFromLatest()).toBe(true);

    const seen: boolean[] = [];
    nav.onVisibleRange((_r, interactive) => seen.push(interactive));
    nav.resetView(false);
    expect(seen[seen.length - 1]).toBe(false);
    nav.resetView(true);
    expect(seen[seen.length - 1]).toBe(true);

    const token = nav.beginPlacing(null);
    nav.centerOn(bars.time[20]);
    nav.finishPlacing(token);
    rafs.pop()!();
    expect(seen[seen.length - 1]).toBe(true);
    nav.dispose();
  });

  it("ChartNavigationController projects synced real price when in view, hides horzLine otherwise, and restores on pointer enter", () => {
    const appliedOpts: unknown[] = [];
    const placed: [number, number][] = [];
    let cleared = 0;
    let crosshairCb: ((param: unknown) => void) | null = null;
    const listeners = new Map<string, EventListener>();
    const timeScale = {
      getVisibleLogicalRange: () => ({ from: 0, to: 10 }),
      setVisibleLogicalRange: () => undefined,
      subscribeVisibleLogicalRangeChange: () => undefined,
      unsubscribeVisibleLogicalRangeChange: () => undefined,
      options: () => ({ barSpacing: 8 }),
      applyOptions: () => undefined,
      width: () => 400,
    };
    const chart = {
      timeScale: () => timeScale,
      subscribeCrosshairMove: (cb: (param: unknown) => void) => { crosshairCb = cb; },
      unsubscribeCrosshairMove: () => undefined,
      applyOptions: (opts: unknown) => appliedOpts.push(opts),
      setCrosshairPosition: (price: number, time: number) => placed.push([price, time]),
      clearCrosshairPosition: () => { cleared += 1; },
    };
    const bars = {
      time: [1000, 2000, 3000],
      closeTime: [1999, 2999, 3999],
      open: [100, 105, 110], high: [106, 112, 115], low: [98, 102, 108], close: [104, 110, 112], volume: [1, 1, 1],
    };
    const main = {
      // Price 100..120 maps linearly onto y = 200..0 (paneHeight = 200).
      priceToCoordinate: (p: number) => 200 - (p - 100) * 10,
    };
    const timeMap = new TimeMap(bars, { kind: "continuous", step: 1000 });
    const element = {
      addEventListener: (type: string, fn: EventListener) => listeners.set(type, fn),
      removeEventListener: (type: string) => listeners.delete(type),
      clientWidth: 400,
    } as unknown as HTMLElement;
    let paneHeight = 200;
    const nav = new ChartNavigationController({
      element, chart: chart as never, getMain: () => main as never, getBars: () => bars,
      getTimeMap: () => timeMap, getType: () => "candles", getBox: () => null, getApplied: () => 3,
      getPricePaneHeight: () => paneHeight, setAutoScale: () => undefined,
    });

    // 1. Same-symbol price inside pane: projects exact cursor price (107.5, NOT candle close 110), keeps horzLine visible.
    nav.showCrosshairAt(2000, { price: 107.5, hideHorzWithoutPrice: true });
    expect(placed[placed.length - 1]).toEqual([107.5, 2000]);
    expect(appliedOpts).toEqual([]);

    // 2. Different symbol (price: null): suppresses horzLine & label while placing vertical line at matching bar time.
    nav.showCrosshairAt(2000, { price: null, hideHorzWithoutPrice: true });
    expect(appliedOpts[appliedOpts.length - 1]).toEqual({ crosshair: { horzLine: { visible: false, labelVisible: false } } });
    expect(placed[placed.length - 1]).toEqual([110, 2000]);

    // 3. Same-symbol price outside pane (price 150 -> y = -300): stays suppressed without redundant applyOptions.
    const countBefore = appliedOpts.length;
    nav.showCrosshairAt(3000, { price: 150, hideHorzWithoutPrice: true });
    expect(appliedOpts.length).toBe(countBefore);
    expect(placed[placed.length - 1]).toEqual([112, 3000]);

    // 4. Pointer enters this chart: restores horzLine immediately.
    listeners.get("pointerenter")!(new Event("pointerenter"));
    expect(appliedOpts[appliedOpts.length - 1]).toEqual({ crosshair: { horzLine: { visible: true, labelVisible: true } } });

    // 5. Collapsed / unlaid-out price pane (paneHeight = 0, coord = 0 at price 120): must hide horzLine rather than falsely passing.
    paneHeight = 0;
    nav.showCrosshairAt(2000, { price: 120, hideHorzWithoutPrice: true });
    expect(appliedOpts[appliedOpts.length - 1]).toEqual({ crosshair: { horzLine: { visible: false, labelVisible: false } } });
    expect(placed[placed.length - 1]).toEqual([110, 2000]);
    paneHeight = 200;

    // 6. Plain showCrosshairAt(time) (used by LayerChart focusTime) restores horzLine and places at bar close.
    nav.showCrosshairAt(2000);
    expect(appliedOpts[appliedOpts.length - 1]).toEqual({ crosshair: { horzLine: { visible: true, labelVisible: true } } });
    expect(placed[placed.length - 1]).toEqual([110, 2000]);

    // 7. Suppress again then clear crosshair: also restores horzLine and clears position.
    nav.showCrosshairAt(2000, { price: null, hideHorzWithoutPrice: true });
    nav.showCrosshairAt(null);
    expect(cleared).toBe(1);
    expect(appliedOpts[appliedOpts.length - 1]).toEqual({ crosshair: { horzLine: { visible: true, labelVisible: true } } });

    // 8. Suppress again then real pointer crosshair event fires: restores horzLine.
    nav.showCrosshairAt(2000, { price: null, hideHorzWithoutPrice: true });
    crosshairCb!({ point: { x: 10, y: 20 }, logical: 1, time: 2000, paneIndex: 0, sourceEvent: {} });
    expect(appliedOpts[appliedOpts.length - 1]).toEqual({ crosshair: { horzLine: { visible: true, labelVisible: true } } });

    nav.dispose();
  });

  it("passes historicalUpdate=true for historical bars in repaintBars and protects hollow_candles and footprint canvas mode", () => {
    const updates: [unknown, boolean | undefined][] = [];
    const proto = ChartView.prototype as unknown as {
      point(index: number): Record<string, unknown>;
      repaintBars(start: number): void;
    };
    const ctx = {
      type: "hollow_candles",
      footprintCanvasActive: false,
      firstRow: 0,
      applied: 3,
      bars: {
        time: [1000, 2000, 3000],
        closeTime: [1999, 2999, 3999],
        open: [10, 20, 15],
        high: [15, 22, 18],
        low: [9, 14, 14],
        close: [14, 15, 17],
        volume: [1, 1, 1],
      },
      options: {
        colors: { clear: "rgba(0,0,0,0)", up: "#0f0", down: "#f00", series: ["#fff"] },
        box: null,
      },
      barColorSources: new Map([[{}, () => "#FFAA00"]]),
      barColorAt: () => "#FFAA00",
      main: { update: (pt: unknown, hist?: boolean) => updates.push([pt, hist]) },
      point: proto.point,
    };

    const rising = proto.point.call(ctx, 0);
    const falling = proto.point.call(ctx, 1);
    expect(rising.color).toBe("rgba(0,0,0,0)");
    expect(rising.borderColor).toBe("#FFAA00");
    expect(rising.wickColor).toBe("#FFAA00");
    expect(falling.color).toBe("#FFAA00");

    proto.repaintBars.call(ctx, 0);
    expect(updates.map(([, hist]) => hist)).toEqual([true, true, false]);

    ctx.type = "footprint";
    ctx.footprintCanvasActive = true;
    expect(proto.point.call(ctx, 0).color).toBeUndefined();
  });

  it("clamps non-negative equity scale margins and decides normal bar spacing restore", () => {
    const clamped = clampNonNegativeScaleMargins(0.10, 260, 0.1, 0.08, true);
    const bottomPrice = 0.10 - (260 - 0.10) * clamped.bottom / (1 - clamped.top - clamped.bottom);
    expect(bottomPrice).toBeGreaterThanOrEqual(-1e-9);
    expect(clampNonNegativeScaleMargins(170, 260, 0.1, 0.08, true).bottom).toBeCloseTo(0.08, 6);

    expect(shouldRestoreNormalBarSpacing(32, 6, true)).toBe(true);
    expect(shouldRestoreNormalBarSpacing(28, 6, false)).toBe(true);
    expect(shouldRestoreNormalBarSpacing(8, 6, false)).toBe(false);
  });

  it("keeps LWC conflation disabled and shifts render window synchronously when scrolling past firstRow", () => {
    const colors = {
      up: "#00aa00", down: "#aa0000", borderUp: "#00aa00", borderDown: "#aa0000",
      wickUp: "#00aa00", wickDown: "#aa0000", background: "#000000", text: "#ffffff",
      textMuted: "#888888", vertGrid: "#111", horzGrid: "#111", separator: "#222",
      crosshair: "#333", crosshairLabel: "#444", watermark: "#555", accent: "#666",
      handleFill: "#fff", series: ["#123456"], fontSize: 12, font: "sans-serif", clear: "rgba(0,0,0,0)",
    } as ChartColors;
    const el = { clientWidth: 800, clientHeight: 400 } as HTMLElement;
    const opts = buildChartOptions(el, {
      zone: { zone: "UTC", dateOnly: false, showSeconds: true },
      type: "candles",
      format: { precision: 1, minMove: 0.1 },
      colors,
      magnet: false,
      box: null,
    }, MAIN_SCALE_MARGINS);
    expect(opts.timeScale?.enableConflation).toBe(false);

    // When viewport crosses past firstRow (ahead < 0), moveWindow runs immediately rather than deferring to rAF.
    expect(chartWindowMoveAction({ from: 7_500, to: 8_000 }, 6_000, 10_000)).toBe("none");
    expect(chartWindowMoveAction({ from: 6_500, to: 7_000 }, 6_000, 10_000)).toBe("defer");
    expect(chartWindowMoveAction({ from: 5_500, to: 6_200 }, 6_000, 10_000)).toBe("immediate");
    expect(chartWindowMoveAction({ from: 5_500, to: 6_200 }, 6_000, 10_000, true)).toBe("none");
    expect(chartWindowMoveAction({ from: -10, to: 500 }, 0, 10_000)).toBe("none");
  });

  it("wires HLC Area chart type and avoids stale bar.x outside visibleRange", () => {
    expect(CHART_TYPES).toContain("hlc_area");
    expect(CHART_TYPE_NAMES.hlc_area).toBeTruthy();

    const colors = {
      up: "#00aa00", down: "#aa0000", borderUp: "#00aa00", borderDown: "#aa0000",
      wickUp: "#00aa00", wickDown: "#aa0000", background: "#000000", text: "#ffffff",
      textMuted: "#888888", vertGrid: "#111", horzGrid: "#111", separator: "#222",
      crosshair: "#333", crosshairLabel: "#444", watermark: "#555", accent: "#666",
      handleFill: "#fff", series: ["#123456"], fontSize: 12, font: "sans-serif",
    } as ChartColors;
    const point = mainPoint("hlc_area", {
      time: [1000], closeTime: [2000], open: [10], high: [15], low: [8], close: [12], volume: [1],
    }, 0, colors, null) as { time: number; high: number; low: number; close: number };
    expect(point.high).toBe(15);
    expect(point.low).toBe(8);
    expect(point.close).toBe(12);

    const series = new HlcAreaSeries();
    expect(series.priceValueBuilder(point)).toEqual([15, 8, 12]);

    const bars = [
      { x: 99999, originalData: { time: 0, high: 20, low: 10, close: 15 } },
      { x: 100, originalData: { time: 60, high: 22, low: 12, close: 18 } },
      { x: 110, originalData: { time: 120, high: 24, low: 14, close: 19 } },
      { x: 99999, originalData: { time: 180, high: 26, low: 16, close: 21 } },
    ];
    series.update({ bars, barSpacing: 10, visibleRange: { from: 1, to: 3 } } as never, {
      ...series.defaultOptions(),
      highLineColor: "#0f0", lowLineColor: "#f00", closeLineColor: "#00f",
      areaTopColor: "rgba(0,255,0,0.2)", areaBottomColor: "rgba(255,0,0,0.2)", lineWidth: 2,
    });
    const { ctx, ops } = fakeCanvasCtx();
    series.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);
    const xs = ops.filter(o => o.op === "moveTo" || o.op === "lineTo").map(o => (o.args as number[])[0]);
    expect(xs).not.toContain(99999);
    expect(xs).toContain(90);
    expect(xs).toContain(120);
  });

  it("keeps rectangles visible when zoomed inside them", () => {
    const figures = [{ type: "rect" as const, attrs: { x: -200, y: -100, width: 800, height: 600 } }];
    expect(onScreen(figures, [{ x: -200, y: -100 }, { x: 600, y: 500 }], 400, 300)).toBe(true);
    const outside = [{ type: "rect" as const, attrs: { x: -500, y: -500, width: 100, height: 100 } }];
    expect(onScreen(outside, [{ x: -500, y: -500 }, { x: -400, y: -400 }], 400, 300)).toBe(false);
  });
});

describe("BrokenLineSeries (linebr / areabr / steplinebr)", () => {
  it("breaks cleanly across na gaps without drawing bridging segments and safely computes boundary x", () => {
    const series = new BrokenLineSeries();
    const bars = [
      { x: 9999, originalData: { time: 0, value: 10, logical: 0 } },
      { x: 100, originalData: { time: 60, value: 12, logical: 1 } },
      { x: 110, originalData: { time: 120 } },
      { x: 120, originalData: { time: 180, value: 20, logical: 3 } },
      { x: 130, originalData: { time: 240, value: 22, logical: 4 } },
      { x: 9999, originalData: { time: 300, value: 25, logical: 5 } },
    ];
    series.update({ bars, barSpacing: 10, visibleRange: { from: 1, to: 5 } } as never, {
      ...series.defaultOptions(),
      mode: "linebr",
      color: "#00ff00",
      lineWidth: 2,
      lineStyle: LineStyle.Solid,
    });
    const { ctx, ops } = fakeCanvasCtx();
    series.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);

    expect(ops.filter(o => o.op === "moveTo").map(o => o.args)).toEqual([[90, 90], [120, 80], [130, 78]]);
    expect(ops.filter(o => o.op === "lineTo").map(o => o.args)).toEqual([[100, 88], [130, 78], [140, 75]]);
    expect(areAdjacentBrokenPoints(bars[1].originalData as BrokenLinePoint, bars[3].originalData as BrokenLinePoint)).toBe(false);
    expect(safeBarX(bars, 0, 1, 5, 10)).toBe(90);
    expect(safeBarX(bars, 5, 1, 5, 10)).toBe(140);
  });

  it("renders steplinebr horizontal-then-vertical steps and areabr fills", () => {
    for (const mode of ["steplinebr", "areabr"] as const) {
      const series = new BrokenLineSeries();
      const bars = [
        { x: 100, originalData: { time: 0, value: 10, logical: 0 } },
        { x: 110, originalData: { time: 60, value: 20, logical: 1 } },
      ];
      series.update({ bars, barSpacing: 10, visibleRange: { from: 0, to: 2 } } as never, {
        ...series.defaultOptions(),
        mode,
        color: "#2962ff",
      });
      const { ctx, ops } = fakeCanvasCtx();
      series.renderer().draw(fakeBitmapTarget(ctx) as never, p => 100 - p);
      if (mode === "steplinebr") {
        expect(ops.filter(o => o.op === "lineTo").map(o => o.args)).toEqual([[110, 90], [110, 80]]);
      } else {
        expect(ops.some(o => o.op === "fill")).toBe(true);
      }
    }
  });
});
