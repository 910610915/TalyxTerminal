import { describe, expect, it, vi } from "vitest";
import { AlertLineDrag, type AlertLineDragHost } from "./alertLineDrag";
import type { AlertLine } from "./alertLines";

function makeFakeElement() {
  const listeners = new Map<string, Set<EventListener>>();
  const captured = new Set<number>();
  return {
    style: { cursor: "" },
    focus: vi.fn(),
    setPointerCapture: (id: number) => { captured.add(id); },
    releasePointerCapture: (id: number) => { captured.delete(id); },
    hasPointerCapture: (id: number) => captured.has(id),
    addEventListener(type: string, fn: EventListener) {
      let set = listeners.get(type);
      if (!set) { set = new Set(); listeners.set(type, set); }
      set.add(fn);
    },
    removeEventListener(type: string, fn: EventListener) {
      listeners.get(type)?.delete(fn);
    },
    emit(type: string, init: Record<string, unknown> = {}) {
      const event = {
        type,
        button: 0,
        pointerId: 1,
        clientX: 100,
        clientY: 100,
        key: "",
        stopPropagation: vi.fn(),
        stopImmediatePropagation: vi.fn(),
        preventDefault: vi.fn(),
        ...init,
      };
      for (const fn of [...(listeners.get(type) ?? [])]) fn(event as unknown as Event);
      return event;
    },
  };
}

function makeDragHarness(nonNegativePrice: boolean, initialPrice = 100) {
  const element = makeFakeElement();
  const line: AlertLine = { key: `a:${initialPrice}`, alertId: "a", price: initialPrice, draggable: true };
  const previews: Array<[string, number]> = [];
  const moved: Array<[string, number]> = [];
  const panning: boolean[] = [];

  const host: AlertLineDragHost = {
    element: element as unknown as HTMLElement,
    paneAt: (_x, y) => ({ pane: 0, y }),
    localY: (_x, y) => y,
    pricePane: () => 0,
    yToPrice: y => 150 - y, // y=50 -> 100, y=150 -> 0, y=170 -> -20
    priceToY: p => 150 - p,
    lineAt: y => (Math.abs(y - (150 - line.price)) <= 4 ? line : null),
    hasLine: key => key === line.key,
    preview: (key, price) => { previews.push([key, price]); },
    precision: () => 2,
    nonNegativePrice: () => nonNegativePrice,
    setPanning: on => { panning.push(on); },
    onMoved: (alertId, price) => { moved.push([alertId, price]); },
  };
  const drag = new AlertLineDrag(host);
  return { element, drag, previews, moved, panning };
}

describe("AlertLineDrag", () => {
  it("tracks cursor ownership per instance (no global WeakSet) and commits valid price moves", () => {
    const h = makeDragHarness(true, 100);
    expect(h.drag.ownsCursor()).toBe(false);
    // Hover over line at y=50
    h.element.emit("pointermove", { clientY: 50 });
    expect(h.drag.ownsCursor()).toBe(true);
    expect(h.element.style.cursor).toBe("ns-resize");

    h.element.emit("pointerdown", { clientY: 50 });
    h.element.emit("pointermove", { clientY: 30 }); // price 120
    h.element.emit("pointerup", { clientY: 30 });
    expect(h.moved).toEqual([["a", 120]]);
    expect(h.panning).toEqual([false, true]);
    expect(h.drag.ownsCursor()).toBe(false);
    h.drag.dispose();
  });

  it("cancels <= 0 prices on non-negative series but allows <= 0 on spread/yield series", () => {
    const equity = makeDragHarness(true, 10);
    equity.element.emit("pointerdown", { clientY: 140 }); // price 10
    equity.element.emit("pointermove", { clientY: 170 }); // price -20
    equity.element.emit("pointerup", { clientY: 170 });
    expect(equity.moved).toEqual([]);
    expect(equity.previews[equity.previews.length - 1]).toEqual(["a:10", 10]);
    equity.drag.dispose();

    const spread = makeDragHarness(false, 10);
    spread.element.emit("pointerdown", { clientY: 140 }); // price 10
    spread.element.emit("pointermove", { clientY: 170 }); // price -20
    spread.element.emit("pointerup", { clientY: 170 });
    expect(spread.moved).toEqual([["a", -20]]);
    spread.drag.dispose();
  });

  it("ignores sub-threshold click jitter and preserves preview across unrelated linesChanged updates", () => {
    const h = makeDragHarness(true, 100.125);
    // 2px micro-jitter click (< ALERT_DRAG_THRESHOLD) must NOT preview or round/commit 100.125 -> 100.13.
    h.element.emit("pointerdown", { clientY: 50 });
    h.element.emit("pointermove", { clientY: 52 });
    h.element.emit("pointerup", { clientY: 52 });
    expect(h.previews).toEqual([]);
    expect(h.moved).toEqual([]);

    // Mid-drag unrelated alert update re-applies the active drag preview.
    h.element.emit("pointerdown", { clientY: 50 });
    h.element.emit("pointermove", { clientY: 30 }); // moved >= 3px -> price 120.13
    const beforeRefresh = h.previews.length;
    h.drag.linesChanged();
    expect(h.previews.length).toBe(beforeRefresh + 1);
    expect(h.previews[h.previews.length - 1]).toEqual(["a:100.125", 120.13]);
    h.element.emit("keydown", { key: "Escape" });
    expect(h.moved).toEqual([]);
    expect(h.previews[h.previews.length - 1]).toEqual(["a:100.125", 100.125]);
    h.drag.dispose();
  });
});
