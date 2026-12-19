import { describe, expect, it, vi } from "vitest";
import { ChartBinding } from "./binding";
import type { CrosshairAt } from "../engine/ChartView";
import type { EventBadgeHit } from "../engine/eventMarksPrimitive";
import { newPanelUi } from "../store";

const SAMPLE_BADGE: EventBadgeHit = {
  kind: "standing",
  key: "E:1000",
  barTime: 1000,
  mark: "E",
  events: [],
  x: 120,
  y: 280,
};

function makeCrosshairHarness(options: {
  tool?: ReturnType<typeof newPanelUi>["tool"];
  interacting?: boolean;
  alertOwnsCursor?: boolean;
  badge?: EventBadgeHit | null;
} = {}) {
  let crosshairHandler: ((at: CrosshairAt | null) => void) | null = null;
  let alertOwnsCursor = options.alertOwnsCursor ?? false;
  let interacting = options.interacting ?? false;
  let badge: EventBadgeHit | null = options.badge ?? null;
  const hoveredEvents: (EventBadgeHit | null)[] = [];
  const hoveredLabels: unknown[] = [];
  const element = { style: { cursor: "" } };
  const ui = { ...newPanelUi(), tool: options.tool ?? null };

  const arm = vi.fn((tool: typeof ui.tool) => {
    element.style.cursor = tool ? "crosshair" : "";
  });
  const setAlertEditing = vi.fn();

  const view = {
    pricePane: 0,
    priceAt: () => 100,
    paneIdAt: () => "price",
    alertLineOwnsCursor: () => alertOwnsCursor,
    setAlertEditing,
    onReadout: () => () => undefined,
    onCrosshair: (listener: (at: CrosshairAt | null) => void) => {
      crosshairHandler = listener;
      return () => undefined;
    },
    onVisibleRange: () => () => undefined,
    chart: { priceScale: () => ({ width: () => 0 }) },
  };

  const binding = {
    chartId: "c-cursor",
    element,
    ui,
    view,
    document: null,
    pointerInside: true,
    pointerPressed: false,
    syncedCrosshair: false,
    pointerCrosshairActive: false,
    controller: {
      arm,
      setOptions: vi.fn(),
      isInteracting: () => interacting,
    },
    eventMarks: {
      badgeAt: () => badge,
    },
    eventCallbacks: {
      onHover: (hit: EventBadgeHit | null) => hoveredEvents.push(hit),
      onClick: vi.fn(),
    },
    onLabelHover: (hit: unknown) => hoveredLabels.push(hit),
    series: {
      hitLabel: () => null,
    },
    events: {
      crosshair: vi.fn(),
    },
    orderFlow: null,
    drawingOptions: () => ({}),
    showDrawings: vi.fn(),
  };

  (ChartBinding.prototype as unknown as { wireViewEvents(v: unknown): void }).wireViewEvents.call(binding, view);

  return {
    binding,
    element,
    hoveredEvents,
    hoveredLabels,
    arm,
    emitCrosshair(at: CrosshairAt | null) {
      crosshairHandler?.(at);
    },
    setUi(patch: Partial<typeof ui>) {
      ChartBinding.prototype.setUi.call(binding, { ...binding.ui, ...patch });
    },
    setAlertOwnsCursor(owned: boolean) { alertOwnsCursor = owned; },
    setInteracting(active: boolean) { interacting = active; },
    setBadge(next: EventBadgeHit | null) { badge = next; },
  };
}

describe("ChartBinding crosshair cursor ownership", () => {
  it("preserves armed drawing tool crosshair cursor across crosshair moves over empty canvas and event badges", () => {
    const h = makeCrosshairHarness({ badge: SAMPLE_BADGE });
    // Idle hover on event badge sets pointer cursor and emits badge hover.
    h.emitCrosshair({ index: 0, time: 1000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("pointer");
    expect(h.hoveredEvents.at(-1)).toBe(SAMPLE_BADGE);

    // Arming a drawing tool switches cursor to crosshair and clears stale badge hover.
    h.setUi({ tool: "trendline" });
    expect(h.element.style.cursor).toBe("crosshair");
    expect(h.hoveredEvents.at(-1)).toBeNull();

    // Moving crosshair over empty plot or over an event badge MUST NOT wipe the crosshair cursor.
    h.emitCrosshair({ index: 1, time: 2000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("crosshair");
    expect(h.hoveredEvents.at(-1)).toBeNull();

    h.setBadge(null);
    h.emitCrosshair({ index: 2, time: 3000, x: 200, y: 150, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("crosshair");

    // Disarming restores normal badge pointer hover and empty default cursor.
    h.setUi({ tool: null });
    expect(h.element.style.cursor).toBe("");
    h.setBadge(SAMPLE_BADGE);
    h.emitCrosshair({ index: 3, time: 4000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("pointer");
    expect(h.hoveredEvents.at(-1)).toBe(SAMPLE_BADGE);
  });

  it("never steals cursor from active drawing drag or alert-line hover", () => {
    const h = makeCrosshairHarness({ badge: SAMPLE_BADGE });

    // Active drawing drag (tool === null, controller.isInteracting() === true) suppresses badge cursor/hover takeover.
    h.element.style.cursor = "grabbing";
    h.setInteracting(true);
    h.emitCrosshair({ index: 0, time: 1000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("grabbing");
    expect(h.hoveredEvents.at(-1)).toBeNull();

    // Alert line resize cursor stays intact when alert line owns the cursor.
    h.setInteracting(false);
    h.element.style.cursor = "ns-resize";
    h.setAlertOwnsCursor(true);
    h.emitCrosshair({ index: 1, time: 2000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("ns-resize");

    // Moving off badge when idle clears cursor back to "".
    h.setAlertOwnsCursor(false);
    h.setBadge(null);
    h.emitCrosshair({ index: 2, time: 3000, x: 240, y: 120, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("");
  });

  it("clears its own badge pointer cursor if a drawing drag starts directly from an event badge", () => {
    const h = makeCrosshairHarness({ badge: SAMPLE_BADGE });

    // Hovering an event badge gives binding ownership of the pointer cursor.
    h.emitCrosshair({ index: 0, time: 1000, x: 120, y: 280, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("pointer");

    // Starting a drawing drag (tool === null, controller.isInteracting() === true) without overwriting element.style.cursor
    // must release the stale badge pointer cursor instead of leaking it across the chart.
    h.setInteracting(true);
    h.emitCrosshair({ index: 1, time: 2000, x: 160, y: 220, paneIndex: 0, fromPointer: true });
    expect(h.element.style.cursor).toBe("");
    expect(h.hoveredEvents.at(-1)).toBeNull();
  });
});
