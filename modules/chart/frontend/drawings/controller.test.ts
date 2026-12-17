import { afterEach, describe, expect, it, vi } from "vitest";
import { DrawingController, type DrawingSurface, type PaneHit } from "./controller";
import type { Drawing, Point } from "./types";
import type { OverlayInteractionHit } from "./interactionGeometry";
import type { DrawingLayer } from "../engine/drawingLayer";
import type { Command } from "../wire";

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
    emit(type: string, payload: Record<string, unknown>) {
      const event = {
        type,
        button: 0,
        buttons: 1,
        clientX: 0,
        clientY: 0,
        shiftKey: false,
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
  if (originalDocument === undefined) {
    delete (globalThis as Record<string, unknown>).document;
  } else {
    globalThis.document = originalDocument;
  }
});

function makeHarness(options: {
  paneId?: string;
  pane?: number;
  drawings?: Drawing[];
  magnet?: "off" | "weak" | "strong";
  weakRange?: number;
  strongRange?: number;
  bars?: { time: number; open: number; high: number; low: number; close: number; volume: number }[];
  hitResult?: { drawing: Drawing; hit: OverlayInteractionHit } | null;
  syncDrawings?: boolean | (() => boolean);
} = {}) {
  const docTarget = fakeTarget();
  globalThis.document = docTarget as unknown as Document;

  const element = fakeTarget();
  const paneId = options.paneId ?? "price";
  const paneIndex = options.pane ?? (paneId === "price" ? 0 : 1);
  const bars = options.bars ?? [
    { time: 1_000, open: 100, high: 110, low: 90, close: 105, volume: 100 },
    { time: 2_000, open: 105, high: 115, low: 95, close: 110, volume: 200 },
  ];
  let shownDrawings = options.drawings ?? [];
  let preview: Drawing | null = null;
  let anchor: { x: number; y: number } | null = null;
  let hitResult = options.hitResult ?? null;
  const commits: Command[][] = [];

  const layer = {
    focus: { selected: null, hovered: null, hoveredHandle: null, dragging: false, dragCursor: null },
    get drawings() { return shownDrawings; },
    get previewDrawing() { return preview; },
    drawing: (id: string) => shownDrawings.find(d => d.id === id) ?? null,
    barSpacing: () => 100,
    width: 600,
    height: 400,
    // Whole-bar pixel conversion: snaps time to 1000ms bars (100px = 1000ms)
    fromPixel: (x: number, y: number): Point => ({ time: Math.round(x / 100) * 1000, price: 200 - y }),
    toPixel: (point: Point) => ({ x: point.time / 10, y: 200 - point.price }),
    hit: () => hitResult,
    setPreview: (d: Drawing | null) => { preview = d; },
    setAnchor: (a: { x: number; y: number } | null) => { anchor = a; },
    redraw: vi.fn(),
    barAt: (x: number) => {
      const idx = Math.round(x / 100) - 1;
      return bars[idx] ?? null;
    },
    priceToY: (price: number) => 200 - price,
    volumeProfilePoc: () => 108,
    show: (list: Drawing[], p: Drawing | null) => { shownDrawings = list; preview = p; },
  } as unknown as DrawingLayer;

  const surface: DrawingSurface = {
    element: element as unknown as HTMLElement,
    layer: (idx: number) => (idx === paneIndex ? layer : null),
    layers: () => [layer],
    paneAt: (clientX: number, clientY: number): PaneHit => ({ pane: paneIndex, paneId, x: clientX, y: clientY }),
    local: (_pane: number, clientX: number, clientY: number): PaneHit => ({ pane: paneIndex, paneId, x: clientX, y: clientY }),
    // Sub-bar precision: 1px = 10ms (no 1000ms bar quantization!)
    freehandPoint: (_pane: number, x: number, y: number): Point => ({ time: Math.round(x * 10), price: 200 - y }),
  };

  const controller = new DrawingController(surface, {
    commit: async cmds => { commits.push(cmds); return true; },
    select: vi.fn(),
    toolDone: vi.fn(),
    open: vi.fn(),
    menu: vi.fn(),
  }, {
    magnet: options.magnet ?? "off",
    weakRange: options.weakRange ?? 30,
    strongRange: options.strongRange ?? 120,
    keepDrawing: false,
    syncDrawings: options.syncDrawings,
  });

  return {
    element,
    docTarget,
    controller,
    commits,
    get preview() { return preview; },
    get anchor() { return anchor; },
    setHit(next: typeof hitResult) { hitResult = next; },
  };
}

describe("DrawingController bug fixes & new behaviors", () => {
  it("does not commit a degenerate zero-length brush stroke on single click without drag", () => {
    const h = makeHarness();
    h.controller.arm("brush");
    h.element.emit("mousedown", { clientX: 120, clientY: 80 });
    h.docTarget.emit("mouseup", { clientX: 120, clientY: 80 });
    expect(h.commits).toHaveLength(0);

    // Moving >= MIN_STROKE_STEP commits a real stroke with sub-bar timestamps.
    h.element.emit("mousedown", { clientX: 120, clientY: 80 });
    h.docTarget.emit("mousemove", { clientX: 135, clientY: 95 });
    h.docTarget.emit("mouseup", { clientX: 135, clientY: 95 });
    expect(h.commits).toHaveLength(1);
    const add = h.commits[0][0] as { type: string; value: Drawing };
    expect(add.type).toBe("drawing.add");
    expect(add.value.points).toEqual([
      { time: 1200, price: 120 },
      { time: 1350, price: 105 },
    ]);
    h.controller.dispose();
  });

  it("preserves sub-bar timestamps when dragging a whole freehand brush stroke", () => {
    const stroke: Drawing = {
      id: "b1", tool: "brush", paneId: "price",
      points: [{ time: 1230, price: 120 }, { time: 1370, price: 110 }],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    const h = makeHarness({
      drawings: [stroke],
      hitResult: { drawing: stroke, hit: { kind: "geometry", geometry: { figureIndex: 0, figureKey: null, distance: 0 } } },
    });
    h.element.emit("mousedown", { clientX: 123, clientY: 80 });
    h.docTarget.emit("mousemove", { clientX: 148, clientY: 90 });
    h.docTarget.emit("mouseup", { clientX: 148, clientY: 90 });
    expect(h.commits).toHaveLength(1);
    const upd = h.commits[0][0] as { type: string; patch: { points: Point[] } };
    expect(upd.type).toBe("drawing.update");
    // Shifted by +25px (+250ms), NOT snapped to whole 1000ms bars!
    expect(upd.patch.points).toEqual([
      { time: 1480, price: 110 },
      { time: 1620, price: 100 },
    ]);
    h.controller.dispose();
  });

  it("blocks PRICE_PANE_TOOLS (volume_profile) on indicator subpanes", () => {
    const h = makeHarness({ paneId: "rsi_1", pane: 1 });
    h.controller.arm("volume_profile");
    h.element.emit("mousemove", { clientX: 100, clientY: 80 });
    expect(h.anchor).toBeNull();
    h.element.emit("mousedown", { clientX: 100, clientY: 80 });
    h.docTarget.emit("mouseup", { clientX: 200, clientY: 120 });
    expect(h.commits).toHaveLength(0);
    h.controller.dispose();
  });

  it("draws magnet preview ring ONLY when pointer actually snapped to an OHLC price", () => {
    const h = makeHarness({ magnet: "weak", weakRange: 10 });
    h.controller.arm("trendline");
    // Bar at x=100 has OHLC 100,110,90,105 -> y = 100,90,110,95.
    // Pointer at y=20 is 70px away -> unsnapped -> no preview ring!
    h.element.emit("mousemove", { clientX: 100, clientY: 20 });
    expect(h.anchor).toBeNull();
    // Pointer at y=92 is 2px from high (y=90) -> snapped -> preview ring at y=90!
    h.element.emit("mousemove", { clientX: 100, clientY: 92 });
    expect(h.anchor).toEqual({ x: 100, y: 90 });
    h.controller.dispose();
  });

  it("supports independent entry-price edge drag and clamps horizontal left/right drags without inversion", () => {
    const pos: Drawing = {
      id: "p1", tool: "long_position", paneId: "price",
      points: [
        { time: 1000, price: 100 }, // entry x=100, y=100
        { time: 2000, price: 120 }, // target x=200, y=80
        { time: 2000, price: 90 },  // stop x=200, y=110
      ],
      text: null, style: {}, settings: {}, visibility: {}, locked: false, visible: true,
    };
    const h = makeHarness({
      drawings: [pos],
      hitResult: {
        drawing: pos,
        hit: {
          kind: "handle",
          handle: { id: "derived:edge:entry", kind: "derived", role: "entry edge", point: { x: 150, y: 100 }, edge: "entry" },
          distance: 0,
        },
      },
    });
    // Drag entry edge alone downward by 5px (price 100 -> 95); target and stop stay untouched!
    h.element.emit("mousedown", { clientX: 150, clientY: 100 });
    h.docTarget.emit("mousemove", { clientX: 150, clientY: 105 });
    h.docTarget.emit("mouseup", { clientX: 150, clientY: 105 });
    expect(h.commits).toHaveLength(1);
    const entryUpd = h.commits[0][0] as { patch: { points: Point[] } };
    expect(entryUpd.patch.points).toEqual([
      { time: 1000, price: 95 },
      { time: 2000, price: 120 },
      { time: 2000, price: 90 },
    ]);

    // Drag left edge past right edge -> must clamp, never invert left > right!
    h.setHit({
      drawing: pos,
      hit: {
        kind: "handle",
        handle: { id: "derived:edge:left", kind: "derived", role: "entry time edge", point: { x: 100, y: 95 }, edge: "left" },
        distance: 0,
      },
    });
    h.element.emit("mousedown", { clientX: 100, clientY: 100 });
    h.docTarget.emit("mousemove", { clientX: 300, clientY: 100 });
    h.docTarget.emit("mouseup", { clientX: 300, clientY: 100 });
    expect(h.commits).toHaveLength(2);
    const clampUpd = h.commits[1][0] as { patch: { points: Point[] } };
    expect(clampUpd.patch.points[0].time).toBeLessThan(clampUpd.patch.points[1].time);

    // Staggered legacy target/stop timestamps (target at 4000, stop at 3000): dragging left edge past 3000 clamps
    // cleanly to 2000 (strictly before inner bound 3000) instead of stalling.
    const staggered: Drawing = {
      ...pos, id: "p2",
      points: [{ time: 1000, price: 100 }, { time: 4000, price: 120 }, { time: 3000, price: 90 }],
    };
    h.setHit({
      drawing: staggered,
      hit: {
        kind: "handle",
        handle: { id: "derived:edge:left", kind: "derived", role: "entry time edge", point: { x: 100, y: 95 }, edge: "left" },
        distance: 0,
      },
    });
    h.element.emit("mousedown", { clientX: 100, clientY: 100 });
    h.docTarget.emit("mousemove", { clientX: 350, clientY: 100 });
    h.docTarget.emit("mouseup", { clientX: 350, clientY: 100 });
    expect(h.commits).toHaveLength(3);
    const stagUpd = h.commits[2][0] as { patch: { points: Point[] } };
    expect(stagUpd.patch.points[0].time).toBe(2000);
    h.controller.dispose();
  });

  it("stamps sync='layout' on new price-pane drawings when syncDrawings is active, and never on subpanes", () => {
    let syncOn = true;
    const priceHarness = makeHarness({ paneId: "price", syncDrawings: () => syncOn });
    priceHarness.controller.arm("hline");
    priceHarness.element.emit("mousedown", { clientX: 100, clientY: 100 });
    expect(priceHarness.commits).toHaveLength(1);
    expect((priceHarness.commits[0][0] as { type: "drawing.add"; value: Drawing }).value.sync).toBe("layout");

    syncOn = false;
    priceHarness.controller.arm("hline");
    priceHarness.element.emit("mousedown", { clientX: 100, clientY: 120 });
    expect(priceHarness.commits).toHaveLength(2);
    expect((priceHarness.commits[1][0] as { type: "drawing.add"; value: Drawing }).value.sync).toBeUndefined();
    priceHarness.controller.dispose();

    const subpaneHarness = makeHarness({ paneId: "pane-rsi", syncDrawings: true });
    subpaneHarness.controller.arm("hline");
    subpaneHarness.element.emit("mousedown", { clientX: 100, clientY: 100 });
    expect(subpaneHarness.commits).toHaveLength(1);
    expect((subpaneHarness.commits[0][0] as { type: "drawing.add"; value: Drawing }).value.sync).toBeUndefined();
    subpaneHarness.controller.dispose();
  });
});
