import { afterEach, describe, expect, it, vi } from "vitest";
import type { IChartApiBase, ISeriesApi, SeriesType } from "lightweight-charts";
import type { ModuleContext } from "@talyx/sdk";
import { DrawingController, type DrawingSurface, type PaneHit } from "./controller";
import { buildOverlayGeometry, buildOverlayRuntimeData } from "./geometry";
import { hitTestOverlayInteractionSurface, overlayControlHandles } from "./interactionGeometry";
import { OVERLAY_TOOL_REGISTRY, overlayInteraction } from "./registry";
import type { Drawing, GeometryBar, Point } from "./types";
import { DrawingLayer, HANDLE_HIT_TOLERANCE, HIT_TOLERANCE } from "../engine/drawingLayer";
import { TimeMap, type FutureBars } from "../engine/timeMap";
import type { Bars } from "../engine/bars";
import type { ChartColors } from "../engine/theme";
import { BindingSeriesManager } from "../chart/bindingStream";
import { FUTURE_BARS, FUTURE_LOW_WATER, loadCalendarFuture, maxDrawingFutureTime } from "../chart/bindingHistory";
import { decideCalendarSync } from "../chart/bindingCalendar";
import { ChartFeed } from "../feed";
import { newPanelUi, store, type ChartEntry, type ChartState } from "../store";
import type { ChartDocument, Command } from "../wire";

const COLORS: ChartColors = {
  background: "#000", text: "#fff", textStrong: "#fff", textMuted: "#888", grid: "#111", font: "sans-serif", fontSize: 12,
  vertGrid: "#111", horzGrid: "#111", crosshair: "#888", crosshairLabel: "#222",
  separator: "#222", watermark: "#333", accent: "#f90", tooltipFill: "#111", clear: "transparent", handleFill: "#000",
  up: "#0f0", down: "#f00", borderUp: "#0f0", borderDown: "#f00", wickUp: "#0f0", wickDown: "#f00",
  series: ["#f90"],
};

function fakeTarget() {
  const listeners = new Map<string, Set<EventListener>>();
  return {
    style: { cursor: "" },
    clientWidth: 600,
    focus: vi.fn(),
    addEventListener(type: string, fn: EventListener) {
      let set = listeners.get(type);
      if (!set) { set = new Set(); listeners.set(type, set); }
      set.add(fn);
    },
    removeEventListener(type: string, fn: EventListener) {
      listeners.get(type)?.delete(fn);
    },
    emit(type: string, payload: Record<string, unknown> = {}) {
      const event = {
        type,
        button: 0,
        buttons: 1,
        detail: 1,
        clientX: 0,
        clientY: 0,
        shiftKey: false,
        key: "",
        stopPropagation: vi.fn(),
        stopImmediatePropagation: vi.fn(),
        preventDefault: vi.fn(),
        ...payload,
      };
      for (const fn of [...(listeners.get(type) ?? [])]) fn(event as unknown as Event);
      return event;
    },
  };
}

const originalDocument = globalThis.document;

afterEach(() => {
  if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
  else globalThis.document = originalDocument;
});

function makeRealLayerHarness(options: {
  bars?: GeometryBar[];
  future?: FutureBars;
  paneId?: string;
  magnet?: "off" | "weak" | "strong";
  priceToCoordinate?: (price: number) => number | null;
  coordinateToPrice?: (y: number) => number | null;
  barSpacing?: number;
  logicalOffset?: { shift: number };
} = {}) {
  const docTarget = fakeTarget();
  globalThis.document = docTarget as unknown as Document;
  const element = fakeTarget();
  const paneId = options.paneId ?? "price";
  const spacing = options.barSpacing ?? 50;
  const shiftBox = options.logicalOffset ?? { shift: 0 };

  const geomBars: GeometryBar[] = options.bars ?? Array.from({ length: 10 }, (_, idx) => ({
    time: 1_000_000 + idx * 60_000,
    open: 100 + idx,
    high: 110 + idx,
    low: 90 + idx,
    close: 105 + idx,
    volume: 100 + idx * 10,
  }));
  const rawBars: Bars = {
    time: geomBars.map(b => b.time),
    closeTime: geomBars.map(b => b.time + 60_000),
    open: geomBars.map(b => b.open),
    high: geomBars.map(b => b.high),
    low: geomBars.map(b => b.low),
    close: geomBars.map(b => b.close),
    volume: geomBars.map(b => b.volume),
  };
  let future: FutureBars = options.future ?? { kind: "continuous", step: 60_000 };
  let timeMap = new TimeMap(rawBars, future);

  const layer = new DrawingLayer({
    timeMap: () => timeMap,
    geometryBars: () => geomBars,
    colors: COLORS,
    formatTime: t => String(t),
    formatPrice: p => p.toFixed(2),
    pointValue: 1,
  });

  const priceToCoord = options.priceToCoordinate ?? ((p: number) => 200 - p);
  const coordToPrice = options.coordinateToPrice ?? ((y: number) => 200 - y);
  const series = {
    priceToCoordinate: priceToCoord,
    coordinateToPrice: coordToPrice,
    getPane: () => ({ getHeight: () => 300 }),
  } as unknown as ISeriesApi<SeriesType, number>;
  const chart = {
    timeScale: () => ({
      width: () => 800,
      options: () => ({ barSpacing: spacing }),
      logicalToCoordinate: (logical: number) => 50 + (logical - shiftBox.shift) * spacing,
      coordinateToLogical: (x: number) => (x - 50) / spacing + shiftBox.shift,
      getVisibleLogicalRange: () => ({ from: shiftBox.shift, to: shiftBox.shift + 15 }),
    }),
  } as unknown as IChartApiBase<number>;

  layer.attached({ chart, series, requestUpdate: vi.fn() } as never);

  const surface: DrawingSurface = {
    element: element as unknown as HTMLElement,
    layer: (idx: number) => (idx === 0 ? layer : null),
    layers: () => [layer],
    paneAt: (clientX: number, clientY: number): PaneHit => ({ pane: 0, paneId, x: clientX, y: clientY }),
    local: (_pane: number, clientX: number, clientY: number): PaneHit => ({ pane: 0, paneId, x: clientX, y: clientY }),
    freehandPoint: (_pane: number, x: number, y: number): Point | null => {
      const logical = (x - 50) / spacing + shiftBox.shift;
      const time = timeMap.toTimeClamped(logical);
      const price = coordToPrice(y);
      return time === null || price === null ? null : { time: Math.round(time), price };
    },
  };

  const commits: Command[][] = [];
  const selectedCalls: (string | null)[] = [];
  const openedCalls: { id: string; tab?: string }[] = [];
  const controller = new DrawingController(surface, {
    commit: async cmds => { commits.push(cmds); return true; },
    select: id => selectedCalls.push(id),
    toolDone: vi.fn(),
    open: (id, tab) => openedCalls.push({ id, tab }),
    menu: vi.fn(),
  }, {
    magnet: options.magnet ?? "off",
    weakRange: 30,
    strongRange: 120,
    keepDrawing: false,
  });

  return {
    element,
    docTarget,
    layer,
    controller,
    commits,
    selectedCalls,
    openedCalls,
    geomBars,
    setFuture(next: FutureBars) {
      future = next;
      timeMap = new TimeMap(rawBars, future);
      layer.redraw();
    },
  };
}

describe("Chart drawing full regression suite (Wave 1C)", () => {
  it("path/polyline keeps all 4 clicked vertices, suppresses hover cursor while drawing, and deduplicates double-click tail", () => {
    const h = makeRealLayerHarness();
    const existing: Drawing = {
      id: "old1", tool: "trendline", paneId: "price",
      points: [{ time: 1_000_000, price: 100 }, { time: 1_120_000, price: 100 }],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([existing], null);

    h.controller.arm("polyline");
    // While armed, hover/hitTest must NOT hijack crosshair with move/pointer cursor.
    h.element.emit("mousemove", { clientX: 100, clientY: 100 });
    expect(h.layer.focus.hovered).toBeNull();
    expect(h.layer.hitTest(100, 100)).toBeNull();

    // Click 1 -> move -> Click 2 -> move -> Click 3 -> move -> Click 4 + double click finish.
    h.element.emit("mousedown", { clientX: 50, clientY: 100, detail: 1 });
    h.docTarget.emit("mouseup", { clientX: 50, clientY: 100 });
    h.docTarget.emit("mousemove", { clientX: 100, clientY: 90 });
    h.element.emit("mousedown", { clientX: 100, clientY: 90, detail: 1 });
    h.docTarget.emit("mouseup", { clientX: 100, clientY: 90 });
    h.docTarget.emit("mousemove", { clientX: 150, clientY: 80 });
    h.element.emit("mousedown", { clientX: 150, clientY: 80, detail: 1 });
    h.docTarget.emit("mouseup", { clientX: 150, clientY: 80 });
    h.docTarget.emit("mousemove", { clientX: 200, clientY: 70 });
    h.element.emit("mousedown", { clientX: 200, clientY: 70, detail: 1 });
    h.docTarget.emit("mouseup", { clientX: 200, clientY: 70 });
    // Second mousedown of a double-click (detail=2) must NOT append a duplicate vertex; dblclick finishes without opening settings.
    h.element.emit("mousedown", { clientX: 200, clientY: 70, detail: 2 });
    h.docTarget.emit("mouseup", { clientX: 200, clientY: 70 });
    h.element.emit("dblclick", { clientX: 200, clientY: 70, detail: 2 });

    expect(h.commits).toHaveLength(1);
    const added = h.commits[0][0] as { type: "drawing.add"; value: Drawing };
    expect(added.type).toBe("drawing.add");
    expect(added.value.points).toEqual([
      { time: 1_000_000, price: 100 },
      { time: 1_060_000, price: 110 },
      { time: 1_120_000, price: 120 },
      { time: 1_180_000, price: 130 },
    ]);
    expect(h.openedCalls).toHaveLength(0);
    h.controller.dispose();
  });

  it("rect exposes all 4 draggable corners, matches handle hit radius to visual rim, and clamps cleanly at calendar future boundary", () => {
    const calendarFuture: FutureBars = {
      kind: "calendar",
      open: [1_600_000, 1_660_000],
      close: [1_660_000, 1_720_000],
      coveredUntil: 1_800_000,
    };
    const h = makeRealLayerHarness({ future: calendarFuture });
    const rect: Drawing = {
      id: "r1", tool: "rect", paneId: "price",
      points: [
        { time: 1_060_000, price: 120 }, // logical 1 -> x=100, y=80
        { time: 1_180_000, price: 100 }, // logical 3 -> x=200, y=100
      ],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([rect], null);

    // All 4 corners + center handle must be generated.
    const handles = overlayControlHandles("rect", [{ x: 100, y: 80 }, { x: 200, y: 100 }]);
    expect(handles.map(item => item.id)).toEqual([
      "anchor:0", "anchor:1", "derived:corner:0-1", "derived:corner:1-0", "derived:center",
    ]);

    // Hover handle hit radius (8px) catches the outer visual rim (6.5px > 5px) instead of falling through to body drag.
    h.layer.focus.hovered = "r1";
    const rimHit = h.layer.hit(100, 106.5); // 6.5px below derived:corner:0-1 (100, 100)
    expect(rimHit?.hit.kind).toBe("handle");
    expect(rimHit?.hit.kind === "handle" && rimHit.hit.handle.id).toBe("derived:corner:0-1");
    expect(HANDLE_HIT_TOLERANCE).toBeGreaterThan(HIT_TOLERANCE);

    // Drag derived:corner:1-0 (top-right corner: x=200, y=80) past calendar future boundary (x=700, y=60):
    // X clamps smoothly to furthest future bar (1_660_000) while Y still moves to price 140 (never freezes!).
    h.element.emit("mousedown", { clientX: 200, clientY: 80 });
    h.docTarget.emit("mousemove", { clientX: 700, clientY: 60 });
    h.docTarget.emit("mouseup", { clientX: 700, clientY: 60 });
    expect(h.commits).toHaveLength(1);
    const cornerUpd = h.commits[0][0] as { type: "drawing.update"; patch: { points: Point[] } };
    expect(cornerUpd.patch.points).toEqual([
      { time: 1_060_000, price: 140 },
      { time: 1_660_000, price: 100 },
    ]);

    // Drag whole rect past future boundary: both endpoints move rigidly and stop together without collapsing/inverting.
    h.layer.show([rect], null);
    h.element.emit("mousedown", { clientX: 150, clientY: 90 });
    // Even if arm(null) is called mid-drag (same tool), drag MUST NOT cancel!
    h.controller.arm(null);
    h.docTarget.emit("mousemove", { clientX: 750, clientY: 70 });
    // Mid-drag BindingSeriesManager.showDrawings() (e.g. live tick/replace/sync) must preserve active preview!
    const doc = {
      panes: [{ id: "price", height: 3, collapsed: false }],
      series: { timeframe: "1m" },
      drawings: { g: [rect] },
      layers: [],
    } as unknown as ChartDocument;
    store.setState({
      charts: {
        c1: {
          chart: { chartId: "c1", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false } as ChartState,
          feed: new ChartFeed(),
        } as unknown as ChartEntry,
      },
    });
    const manager = new BindingSeriesManager("c1");
    manager.showDrawings({ layer: (idx: number) => (idx === 0 ? h.layer : null) } as never, newPanelUi(), []);
    expect(h.layer.previewDrawing).not.toBeNull();
    h.docTarget.emit("mouseup", { clientX: 750, clientY: 70 });

    expect(h.commits).toHaveLength(2);
    const bodyUpd = h.commits[1][0] as { type: "drawing.update"; patch: { points: Point[] } };
    expect(bodyUpd.patch.points[1].time).toBe(1_660_000);
    // Rigid 2-bar width preserved (1_660_000 - 1_540_000 = 120_000ms), never flipped or collapsed!
    expect(bodyUpd.patch.points[1].time - bodyUpd.patch.points[0].time).toBe(120_000);
    expect(bodyUpd.patch.points[0].price).toBe(140);
    expect(bodyUpd.patch.points[1].price).toBe(120);
    h.controller.dispose();
  });

  it("preserves cross-timeframe timestamps on vertical-only drag, resists bar-shift mid-drag, and keeps subpane magnet isolated", () => {
    const shiftBox = { shift: 0 };
    const h = makeRealLayerHarness({ logicalOffset: shiftBox });
    // Drawing anchor has a sub-bar 15m timestamp (1_075_000 sits 25% inside bar 1 [1_060_000..1_120_000]).
    const crossTfRect: Drawing = {
      id: "r-cross", tool: "rect", paneId: "price",
      points: [
        { time: 1_075_000, price: 120 },
        { time: 1_195_000, price: 100 },
      ],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([crossTfRect], null);
    h.element.emit("mousedown", { clientX: 162, clientY: 90 });
    // Pure vertical drag (-10px): timestamps MUST stay exact 1_075_000 / 1_195_000 (not quantized to 1_060_000!).
    h.docTarget.emit("mousemove", { clientX: 165, clientY: 80 });
    h.docTarget.emit("mouseup", { clientX: 165, clientY: 80 });
    expect(h.commits).toHaveLength(1);
    const vert = h.commits[0][0] as { patch: { points: Point[] } };
    expect(vert.patch.points).toEqual([
      { time: 1_075_000, price: 130 },
      { time: 1_195_000, price: 110 },
    ]);

    // Mid-drag viewport shift (new bar arrives shifting logical viewport by +2): horizontal delta stays anchored in logical space.
    h.layer.show([crossTfRect], null);
    h.element.emit("mousedown", { clientX: 162, clientY: 90 });
    shiftBox.shift = 2; // Chart shifted 2 bars left while pointer stays at same clientX=162 -> logical moved +2 bars
    h.docTarget.emit("mousemove", { clientX: 162, clientY: 90 });
    h.docTarget.emit("mouseup", { clientX: 162, clientY: 90 });
    expect(h.commits).toHaveLength(2);
    const shifted = h.commits[1][0] as { patch: { points: Point[] } };
    expect(shifted.patch.points[0].time).toBe(1_180_000);
    h.controller.dispose();

    // Subpane magnet must NEVER snap to main-pane OHLC prices.
    const sub = makeRealLayerHarness({ paneId: "pane-rsi", magnet: "strong" });
    sub.controller.arm("trendline");
    sub.element.emit("mousemove", { clientX: 50, clientY: 92 }); // 2px from main bar high=110 (y=90)
    sub.element.emit("mousedown", { clientX: 50, clientY: 92 });
    sub.docTarget.emit("mousemove", { clientX: 150, clientY: 92 });
    sub.docTarget.emit("mouseup", { clientX: 150, clientY: 92 });
    const subAdd = sub.commits[0][0] as { value: Drawing };
    // Price stays at exact pointer price (200 - 92 = 108), NOT snapped to main OHLC 110!
    expect(subAdd.value.points[0].price).toBe(108);
    sub.controller.dispose();
  });

  it("never auto-commits 3-7 point step tools on slight first-point drag", () => {
    const multiPointStepTools = OVERLAY_TOOL_REGISTRY.filter(
      tool => overlayInteraction(tool.id) === "step"
        && tool.points.kind === "exact"
        && tool.points.count >= 3
        && tool.id !== "long_position"
        && tool.id !== "short_position",
    );
    expect(multiPointStepTools.length).toBeGreaterThanOrEqual(18);
    for (const tool of multiPointStepTools) {
      const h = makeRealLayerHarness();
      h.controller.arm(tool.id);
      h.element.emit("mousedown", { clientX: 50, clientY: 100 });
      h.docTarget.emit("mousemove", { clientX: 62, clientY: 100 }); // 12px > 6px micro-drag
      h.docTarget.emit("mouseup", { clientX: 62, clientY: 100 });
      expect(h.commits, `${tool.id} committed prematurely on first micro-drag`).toHaveLength(0);
      expect(h.controller.hasActivePreview()).toBe(true);
      h.controller.dispose();
    }
  });

  it("syncs layer.focus.selected after 1-point & position placement, and Delete while making cancels without deleting", () => {
    const h = makeRealLayerHarness();
    const older: Drawing = {
      id: "existing-old", tool: "hline", paneId: "price",
      points: [{ time: 1_000_000, price: 95 }],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([older], null);
    h.controller.select("existing-old");

    // Place a 1-point hline: focus.selected must move to the new hline so Delete targets it (NOT existing-old).
    h.controller.arm("hline");
    h.element.emit("mousedown", { clientX: 100, clientY: 80 });
    h.docTarget.emit("mouseup", { clientX: 100, clientY: 80 });
    expect(h.commits).toHaveLength(1);
    const createdId = (h.commits[0][0] as { value: Drawing }).value.id;
    expect(h.layer.focus.selected).toBe(createdId);

    // Pressing Esc clears the selection cleanly.
    h.element.emit("keydown", { key: "Escape" });
    expect(h.layer.focus.selected).toBeNull();

    // Place a long_position: focus.selected syncs to the position; Delete removes the position (not existing-old).
    h.controller.arm("long_position");
    h.element.emit("mousedown", { clientX: 100, clientY: 100 });
    h.docTarget.emit("mouseup", { clientX: 100, clientY: 100 });
    const posId = (h.commits[1][0] as { value: Drawing }).value.id;
    expect(h.layer.focus.selected).toBe(posId);
    h.element.emit("keydown", { key: "Delete" });
    expect(h.commits[2]).toEqual([{ type: "drawing.delete", id: posId }]);

    // While actively making a 2-point trendline, pressing Delete cancels creation and sends NO drawing.delete!
    h.controller.arm("trendline");
    h.element.emit("mousedown", { clientX: 100, clientY: 100 });
    h.docTarget.emit("mouseup", { clientX: 100, clientY: 100 });
    expect(h.controller.hasActivePreview()).toBe(true);
    h.element.emit("keydown", { key: "Delete" });
    expect(h.controller.hasActivePreview()).toBe(false);
    expect(h.commits).toHaveLength(3); // no extra invalid delete command!
    h.controller.dispose();
  });

  it("position right-edge drag clamps at future edge without collapsing to 1 bar, and placement succeeds at future boundary", () => {
    const calendarFuture: FutureBars = {
      kind: "calendar",
      open: [1_600_000, 1_660_000],
      close: [1_660_000, 1_720_000],
      coveredUntil: 1_800_000,
    };
    const h = makeRealLayerHarness({ future: calendarFuture });
    const pos: Drawing = {
      id: "pos-1", tool: "long_position", paneId: "price",
      points: [
        { time: 1_060_000, price: 100 }, // logical 1 -> x=100
        { time: 1_300_000, price: 120 }, // logical 5 -> x=300 (4 bars wide)
        { time: 1_300_000, price: 90 },
      ],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([pos], null);
    h.controller.select("pos-1");

    // Drag right edge (x=300, y=90, away from entry y=100) far past the future boundary (x=780): must clamp to 1_660_000 (not collapse to 1_120_000!).
    h.element.emit("mousedown", { clientX: 300, clientY: 90 });
    h.docTarget.emit("mousemove", { clientX: 780, clientY: 90 });
    h.docTarget.emit("mouseup", { clientX: 780, clientY: 90 });
    expect(h.commits).toHaveLength(1);
    const upd = h.commits[0][0] as { patch: { points: Point[] } };
    expect(upd.patch.points[1].time).toBe(1_660_000);
    expect(upd.patch.points[1].time - upd.patch.points[0].time).toBeGreaterThan(60_000);

    // One-click placement right at the furthest future bar (logical 11 -> x=600) succeeds instead of silently failing.
    h.controller.arm("long_position");
    h.element.emit("mousedown", { clientX: 600, clientY: 100 });
    h.docTarget.emit("mouseup", { clientX: 600, clientY: 100 });
    expect(h.commits).toHaveLength(2);
    const created = (h.commits[1][0] as { value: Drawing }).value;
    expect(created.points[0].time).not.toBe(created.points[1].time);
    h.controller.dispose();
  });

  it("highlighter honors custom color & lineWidth, brush avoids double fill & skips magnet on endpoint drag", () => {
    const h = makeRealLayerHarness({ magnet: "strong" });
    const pts = [{ x: 50, y: 100 }, { x: 120, y: 100 }];
    const thin = buildOverlayGeometry("highlighter", pts, { width: 600, height: 300 }, {
      toolType: "highlighter", text: null, readout: null, style: { color: "#00ff88", lineWidth: 1 },
    });
    const thick = buildOverlayGeometry("highlighter", pts, { width: 600, height: 300 }, {
      toolType: "highlighter", text: null, readout: null, style: { color: "#00ff88", lineWidth: 4 },
    });
    // Custom color clears hardcoded --tx-ember-wash override; thicker lineWidth widens polygon bbox.
    expect(thin[0].styles?.color).toBeUndefined();
    const ySpan = (fig: (typeof thin)[0]) => {
      const coords = fig.attrs.coordinates as { y: number }[];
      return Math.max(...coords.map(c => c.y)) - Math.min(...coords.map(c => c.y));
    };
    expect(ySpan(thick[0])).toBeGreaterThan(ySpan(thin[0]) * 2);

    // Brush single fill (no double fill()) and Highlighter custom color in canvas renderer.
    const fillCalls: string[] = [];
    const fakeCtx = {
      save: vi.fn(), restore: vi.fn(), setLineDash: vi.fn(),
      beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), closePath: vi.fn(),
      stroke: vi.fn(), fillRect: vi.fn(), strokeRect: vi.fn(), arc: vi.fn(),
      translate: vi.fn(), rotate: vi.fn(), fillText: vi.fn(),
      fillStyle: "", strokeStyle: "", lineWidth: 1, lineCap: "round", lineJoin: "round", font: "", textAlign: "left", textBaseline: "bottom",
      fill() { fillCalls.push(String(this.fillStyle)); },
    };
    const brush: Drawing = {
      id: "br1", tool: "brush", paneId: "price",
      points: [{ time: 1_000_000, price: 100 }, { time: 1_060_000, price: 110 }],
      text: null, style: { color: "#3366ff", lineWidth: 3 }, settings: {}, visibility: {}, locked: false, visible: true,
    };
    const hl: Drawing = {
      id: "hl1", tool: "highlighter", paneId: "price",
      points: [{ time: 1_000_000, price: 95 }, { time: 1_060_000, price: 95 }],
      text: null, style: { color: "#00ff88", lineWidth: 2 }, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([brush, hl], null);
    const renderer = h.layer.paneViews()[0].renderer()!;
    renderer.draw({ useMediaCoordinateSpace: (fn: (scope: { context: typeof fakeCtx }) => void) => fn({ context: fakeCtx }) } as never);
    expect(fillCalls).toHaveLength(2); // 1 fill for brush (not 2!), 1 fill for highlighter
    expect(fillCalls[0]).toBe("#3366ff");
    expect(fillCalls[1]).toContain("rgba(0, 255, 136");

    // Dragging a brush endpoint with strong magnet active does NOT snap to OHLC.
    h.controller.select("br1");
    h.element.emit("mousedown", { clientX: 100, clientY: 90 });
    h.docTarget.emit("mousemove", { clientX: 112, clientY: 93 }); // sub-bar x=112, price=107 (near OHLC 111)
    h.docTarget.emit("mouseup", { clientX: 112, clientY: 93 });
    expect(h.commits).toHaveLength(1);
    const brUpd = h.commits[0][0] as { patch: { points: Point[] } };
    expect(brUpd.patch.points[1].price).toBe(107);
    h.controller.dispose();
  });

  it("skips unprojectable log-scale regression_trend channels instead of clamping to y=0, and avoids reverse extended drawings", () => {
    const h = makeRealLayerHarness({
      priceToCoordinate: price => (price <= 0 ? null : 200 - price),
      bars: [
        { time: 1_000_000, open: 2, high: 3, low: 1, close: 2, volume: 100 },
        { time: 1_060_000, open: 2, high: 10, low: 1, close: 10, volume: 100 },
        { time: 1_120_000, open: 10, high: 10, low: 1, close: 1, volume: 100 },
      ],
    });
    const reg: Drawing = {
      id: "reg1", tool: "regression_trend", paneId: "price",
      points: [{ time: 1_000_000, price: 2 }, { time: 1_120_000, price: 1 }],
      text: null, style: {}, settings: { lowerEnabled: true, lowerDeviation: 5, upperEnabled: true, upperDeviation: 1 },
      visibility: {}, locked: false, visible: true,
    };
    h.layer.show([reg], null);
    // Lower band goes negative -> priceToCoordinate returns null -> must NOT draw a line at y=0!
    expect(h.layer.hit(100, 0)).toBeNull();
    h.controller.dispose();

    // Extended horizontal_ray, rect, and fib with anchors scrolled right of viewport (x > bounds.width) must NOT draw backwards into viewport.
    const bounds = { width: 400, height: 300 };
    const rayFigs = buildOverlayGeometry("horizontal_ray", [{ x: 500, y: 100 }], bounds, { toolType: "horizontal_ray", text: null, readout: null });
    const rayCoords = rayFigs[0].attrs.coordinates as { x: number }[];
    expect(rayCoords[0].x).toBe(500);
    expect(rayCoords[1].x).toBe(500); // never 400 (< 500)!

    const rectFigs = buildOverlayGeometry("rect", [{ x: 480, y: 80 }, { x: 520, y: 120 }], bounds, {
      toolType: "rect", text: null, readout: null, settings: { extendRight: true },
    });
    expect((rectFigs[0].attrs as { x: number; width: number }).x).toBe(480);
    expect((rectFigs[0].attrs as { x: number; width: number }).width).toBe(40);

    const fibFigs = buildOverlayGeometry("fib", [{ x: 480, y: 80 }, { x: 520, y: 120 }], bounds, {
      toolType: "fib", text: null, readout: null, levels: [0, 1], settings: { extendRight: true },
    });
    const levelLine = fibFigs.find(f => f.key === "level:0")!;
    const fibCoords = levelLine.attrs.coordinates as { x: number }[];
    expect(fibCoords[0].x).toBe(480);
    expect(fibCoords[1].x).toBe(520);
  });

  it("memoizes anchored_vwap via runtimeCache and projects partially off-coverage future rectangles instead of vanishing", () => {
    const calendarFuture: FutureBars = {
      kind: "calendar",
      open: [1_600_000, 1_660_000],
      close: [1_660_000, 1_720_000],
      coveredUntil: 1_720_000,
    };
    const h = makeRealLayerHarness({ future: calendarFuture });
    const vwap: Drawing = {
      id: "vwap1", tool: "anchored_vwap", paneId: "price",
      points: [{ time: 1_000_000, price: 100 }],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    // Rectangle whose left anchor is in loaded history and right anchor is +36h beyond loaded calendar coverage.
    const futureRect: Drawing = {
      id: "rect-future", tool: "rect", paneId: "price",
      points: [
        { time: 1_120_000, price: 120 }, // logical 2 -> x=150, y=80
        { time: 1_120_000 + 36 * 3_600_000, price: 100 }, // way past coveredUntil
      ],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    h.layer.show([vwap, futureRect], null);
    h.layer.hit(200, 90);

    // 1. anchored_vwap populated base.anchoredVwap in runtimeCache and reuses it across redraws.
    const cache = (h.layer as unknown as { runtimeCache: Map<string, { base: { anchoredVwap?: unknown[] } }> }).runtimeCache;
    const cachedVwap = cache.get("vwap1")?.base;
    expect(cachedVwap?.anchoredVwap?.length).toBeGreaterThan(0);
    h.layer.updateAllViews();
    h.layer.hit(200, 90);
    expect(cache.get("vwap1")?.base).toBe(cachedVwap);

    // 2. futureRect is NOT silently dropped; its visible region on screen is hittable and rendered!
    const rectHit = h.layer.hit(250, 90);
    expect(rectHit?.drawing.id).toBe("rect-future");
    h.controller.dispose();
  });

  it("dynamically pages future calendar across a 48h weekend for a +36h 15m->1m rectangle and refills after 700 live 1m bars", async () => {
    const MIN = 60_000;
    const HOUR = 3_600_000;
    // Friday 15:00 UTC -> last 1m bar; weekend gap 48h -> Monday 15:00 UTC resumes trading for 5 days (7200 1m bars).
    const fridayLast = Date.UTC(2026, 2, 6, 15, 0, 0); // Friday
    const mondayResume = fridayLast + 48 * HOUR; // +48h across weekend
    const rectRightTime = mondayResume + 36 * HOUR; // +84h wall clock, +36h trading hours (2160 1m bars)

    const allFutureOpen: number[] = [];
    const allFutureClose: number[] = [];
    for (let i = 0; i < 4000; i++) {
      const tOpen = mondayResume + i * MIN;
      allFutureOpen.push(tOpen);
      allFutureClose.push(tOpen + MIN);
    }

    const calls: { start: number; end: number; after?: string; limit?: number }[] = [];
    const fakeCtx = {
      actions: {
        call: async (_action: string, req: { start: string; end: string; after?: string | null; limit?: number }) => {
          const startMs = Math.round(Number(req.start) / 1e6);
          const endMs = Math.round(Number(req.end) / 1e6);
          const afterMs = req.after ? Math.round(Number(req.after) / 1e6) : null;
          calls.push({ start: startMs, end: endMs, after: req.after ?? undefined, limit: req.limit });
          const limit = req.limit ?? 250;
          const matched = allFutureOpen
            .map((o, idx) => ({ o, c: allFutureClose[idx] }))
            .filter(item => item.o >= startMs && item.o <= endMs && (afterMs === null || item.o > afterMs));
          const page = matched.slice(0, limit);
          const hasMore = matched.length > limit;
          return {
            timezone: "America/New_York",
            evidence: "verified",
            coveredFrom: "2026-01-01",
            coveredUntil: "2027-01-01",
            open: page.map(item => `${item.o}000000`),
            close: page.map(item => `${item.c}000000`),
            next: hasMore ? `${page[page.length - 1].o}000000` : null,
            reason: null,
          };
        },
      },
    } as unknown as ModuleContext;

    const feed = new ChartFeed();
    feed.bars = {
      time: [fridayLast - MIN, fridayLast],
      closeTime: [fridayLast, fridayLast + MIN],
      open: [100, 101], high: [102, 103], low: [99, 100], close: [101, 102], volume: [10, 10],
    };
    const doc = {
      instrument: { calendarId: "XNYS" },
      series: { seriesId: "s-1m", timeframe: "1m", sessionScope: "regular" },
      drawings: {
        g: [{
          id: "purple-rect", tool: "rect", paneId: "price", visible: true, locked: false,
          points: [{ time: fridayLast, price: 100 }, { time: rectRightTime, price: 110 }],
          style: {}, settings: {}, visibility: {},
        }],
      },
    } as unknown as ChartDocument;
    store.setState({
      charts: {
        "c-1m": {
          chart: { chartId: "c-1m", revision: 1, document: doc, drawingGroup: "g", canUndo: false, canRedo: false } as ChartState,
          feed,
        } as unknown as ChartEntry,
      },
    });

    expect(maxDrawingFutureTime(doc, "g")).toBe(rectRightTime);
    const initial = await loadCalendarFuture(fakeCtx, "c-1m", doc);
    expect(initial.future.kind).toBe("calendar");
    if (initial.future.kind === "calendar") {
      // Must cross the 48h weekend AND cover rectRightTime via multi-page fetching (2000 + next page).
      expect(initial.future.open.length).toBeGreaterThanOrEqual(2161);
      expect(initial.future.open[initial.future.open.length - 1]).toBeGreaterThanOrEqual(rectRightTime);
      const tm = new TimeMap(feed.bars, initial.future);
      expect(tm.toLogical(rectRightTime)).not.toBeNull();
    }
    expect(calls.length).toBeGreaterThanOrEqual(2);

    // Simulate 700 live 1m bars advancing past Monday resume, consuming future bars, and verify refill keeps headroom >= FUTURE_BARS.
    const liveLast = mondayResume + 2000 * MIN;
    for (let i = 0; i < 700; i++) {
      const tOpen = mondayResume + (1301 + i) * MIN;
      feed.bars.time.push(tOpen);
      feed.bars.closeTime.push(tOpen + MIN);
    }
    const beforeRefill = new TimeMap(feed.bars, initial.future);
    // Suppose remaining future bars dropped below FUTURE_LOW_WATER, trigger incremental refill.
    const refilled = await loadCalendarFuture(fakeCtx, "c-1m", doc, {
      anchorMs: liveLast,
      existing: initial.future,
      existingZone: initial.zone,
      drawingGroup: "g",
    });
    expect(refilled.future.kind).toBe("calendar");
    if (refilled.future.kind === "calendar") {
      const tmAfter = new TimeMap(feed.bars, refilled.future);
      expect(tmAfter.futureRemaining()).toBeGreaterThanOrEqual(FUTURE_BARS);
      expect(tmAfter.toLogical(rectRightTime)).not.toBeNull();
    }
    expect(beforeRefill).toBeDefined();
    expect(FUTURE_LOW_WATER).toBeLessThan(FUTURE_BARS);

    // 0-day backward blindspot: ANY backward move (3 hours, 3 days, 20 days, or 2 years) or unanchored initial future
    // MUST force a full re-anchor from `lastBarTime` instead of reusing a later-anchored calendar slice.
    const anchorLive = Date.parse("2026-12-26T12:00:00Z");
    const future2026 = {
      kind: "calendar" as const,
      open: Array.from({ length: 400 }, (_, i) => anchorLive + (i + 1) * 15 * MIN),
      close: Array.from({ length: 400 }, (_, i) => anchorLive + (i + 2) * 15 * MIN),
      coveredUntil: Date.parse("2027-01-10T00:00:00Z"),
    };
    expect(decideCalendarSync({ future: future2026, lastBarTime: anchorLive - 3 * HOUR, anchoredAt: anchorLive, drawingMax: null })).toBe("reanchor");
    expect(decideCalendarSync({ future: future2026, lastBarTime: anchorLive - 3 * 24 * HOUR, anchoredAt: anchorLive, drawingMax: null })).toBe("reanchor");
    expect(decideCalendarSync({ future: future2026, lastBarTime: anchorLive - 20 * 24 * HOUR, anchoredAt: anchorLive, drawingMax: null })).toBe("reanchor");
    expect(decideCalendarSync({ future: future2026, lastBarTime: Date.parse("2024-05-13T12:00:00Z"), anchoredAt: null, drawingMax: null })).toBe("reanchor");
    // Forward progression with healthy headroom stays "none"; low headroom or extended drawing triggers "extend".
    expect(decideCalendarSync({ future: future2026, lastBarTime: anchorLive + 60 * MIN, anchoredAt: anchorLive, drawingMax: null })).toBe("none");
    expect(decideCalendarSync({ future: future2026, lastBarTime: future2026.open[350], anchoredAt: anchorLive, drawingMax: null })).toBe("extend");
    expect(decideCalendarSync({ future: future2026, lastBarTime: anchorLive, anchoredAt: anchorLive, drawingMax: future2026.open[399] + HOUR })).toBe("extend");
    // Jumping past the end of loaded future slots (e.g. exit historical replay back to live) forces fresh "reanchor".
    expect(decideCalendarSync({ future: future2026, lastBarTime: future2026.open[399] + 24 * HOUR, anchoredAt: anchorLive, drawingMax: null })).toBe("reanchor");
  });

  it("clears stale script_error in store when indicator params change so legend returns to calculating", async () => {
    const mkDoc = (period: number) => ({
      series: { seriesId: "s1", timeframe: "1m" },
      instrument: { instrumentId: "okx:BTC/USDT" },
      indicators: [{ id: "ind1", definition: { source: "user", id: "smc.py" }, params: { period }, paneId: "price", visible: true, styles: {} }],
      panes: [{ id: "price", height: 3, collapsed: false }],
      drawings: {},
      comparisons: [],
      layers: [],
      display: {},
    }) as unknown as ChartDocument;
    const mkState = (revision: number, period: number): ChartState => ({
      chartId: "c-err", revision, document: mkDoc(period), drawingGroup: "g", canUndo: false, canRedo: false,
    });
    store.setState({
      charts: {
        "c-err": {
          chart: mkState(1, 14),
          feed: new ChartFeed(),
          indicatorErrors: { ind1: { code: "script_error", message: "TypeError: boom" } },
        } as unknown as ChartEntry,
      },
    });
    const ctx = {
      routes: {
        fetch: async () => ({ ok: true, json: async () => mkState(2, 20) }),
      },
    } as unknown as ModuleContext;
    const { commit } = await import("../store");
    const ok = await commit(ctx, "c-err", [{ type: "indicator.update", id: "ind1", patch: { params: { period: 20 } } }]);
    expect(ok).toBe(true);
    expect(store.getState().charts["c-err"].indicatorErrors.ind1).toBeUndefined();
  });

  it("exports hitTestOverlayInteractionSurface honoring handleTolerance separately from geometry tolerance", () => {
    const hit = hitTestOverlayInteractionSurface({
      type: "rect",
      figures: [{ type: "rect", attrs: { x: 0, y: 0, width: 100, height: 100 } }],
      handles: [{ id: "anchor:0", kind: "anchor", role: "corner", point: { x: 0, y: 0 } }],
      tolerance: 5,
      handleTolerance: 8,
    }, { x: 7, y: 0 });
    expect(hit?.kind).toBe("handle");
  });

  it("buildOverlayRuntimeData caches anchoredVwap points for DrawingLayer reuse", () => {
    const data = buildOverlayRuntimeData(
      "anchored_vwap",
      [{ timestamp: 1_000, value: 100 }],
      [
        { time: 1_000, open: 100, high: 110, low: 90, close: 105, volume: 100 },
        { time: 2_000, open: 105, high: 115, low: 95, close: 110, volume: 200 },
      ],
    );
    expect(data.anchoredVwap).toHaveLength(2);
    expect(data.anchoredVwap?.[0].value).toBeTypeOf("number");
  });
});
