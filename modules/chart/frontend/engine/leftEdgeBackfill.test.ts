import { afterEach, describe, expect, it, vi } from "vitest";
import { ChartNavigationController } from "./chartViewNavigation";
import { computeLeftEdgeRevealFrom, isLeftEdgeWheelDemand } from "./chartViewScale";
import { TimeMap } from "./timeMap";

function createNavHarness(barCount = 50, initialRange = { from: 0, to: 49 }) {
  const rafs: (() => void)[] = [];
  vi.stubGlobal("requestAnimationFrame", (cb: () => void) => { rafs.push(cb); return rafs.length; });
  vi.stubGlobal("cancelAnimationFrame", () => undefined);

  let currentRange = { ...initialRange };
  const rangeCbs: ((r: { from: number; to: number } | null) => void)[] = [];
  const listeners = new Map<string, Set<EventListener>>();
  const element = {
    addEventListener: (type: string, cb: EventListener) => {
      let set = listeners.get(type);
      if (!set) { set = new Set(); listeners.set(type, set); }
      set.add(cb);
    },
    removeEventListener: (type: string, cb: EventListener) => {
      listeners.get(type)?.delete(cb);
    },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 400 }),
    clientWidth: 800,
  };
  const emit = (type: string, event: Record<string, unknown>) => {
    for (const cb of listeners.get(type) ?? []) cb(event as unknown as Event);
  };
  const timeScale = {
    getVisibleLogicalRange: () => currentRange,
    setVisibleLogicalRange: (next: { from: number; to: number }) => {
      currentRange = next;
      for (const cb of rangeCbs) cb(currentRange);
    },
    subscribeVisibleLogicalRangeChange: (cb: (r: { from: number; to: number } | null) => void) => rangeCbs.push(cb),
    unsubscribeVisibleLogicalRangeChange: () => undefined,
    options: () => ({ barSpacing: 800 / (barCount + 10) }),
    applyOptions: () => undefined,
    width: () => 800,
    height: () => 28,
  };
  const chart = {
    timeScale: () => timeScale,
    priceScale: () => ({ width: () => 0 }),
    subscribeCrosshairMove: () => undefined,
    unsubscribeCrosshairMove: () => undefined,
  };
  const bars = {
    time: Array.from({ length: barCount }, (_, i) => (i + 1) * 1_000),
    closeTime: Array.from({ length: barCount }, (_, i) => (i + 2) * 1_000),
    open: Array(barCount).fill(100),
    high: Array(barCount).fill(101),
    low: Array(barCount).fill(99),
    close: Array(barCount).fill(100),
    volume: Array(barCount).fill(10),
  };
  const timeMap = new TimeMap(bars, { kind: "continuous", step: 1_000 });
  const nav = new ChartNavigationController({
    element: element as unknown as HTMLElement,
    chart: chart as never,
    getMain: () => ({} as never),
    getBars: () => bars,
    getTimeMap: () => timeMap,
    getType: () => "candles",
    getBox: () => null,
    getApplied: () => barCount,
    getPricePaneHeight: () => 400,
    setAutoScale: () => undefined,
  });
  return { nav, emit, rangeCbs, getRange: () => currentRange, setRange: (r: { from: number; to: number }) => { currentRange = r; }, rafs };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("HF-01 left-edge 1s navigation and reveal invariants", () => {
  it("detects left-edge wheel zoom-out and sideways left-scroll when already clamped at bar 0", () => {
    expect(isLeftEdgeWheelDemand({ from: 0, to: 50 }, -40, 0)).toBe(true);
    expect(isLeftEdgeWheelDemand({ from: 0, to: 50 }, 0, 120)).toBe(true);
    expect(isLeftEdgeWheelDemand({ from: 0, to: 50 }, 40, 0)).toBe(false);
    expect(isLeftEdgeWheelDemand({ from: 0, to: 50 }, 0, -120)).toBe(false);
    expect(isLeftEdgeWheelDemand({ from: 15, to: 65 }, -40, 0)).toBe(false);

    const { nav, emit } = createNavHarness(50, { from: 0, to: 59 });
    const demands: { from: number; to: number }[] = [];
    nav.onLeftEdgeDemand(r => demands.push(r));

    // Sideways wheel left at left edge -> must emit demand rather than silently returning.
    emit("wheel", {
      deltaX: -60, deltaY: 0, deltaMode: 0, clientX: 200,
      preventDefault: () => undefined, stopPropagation: () => undefined,
    });
    expect(demands.length).toBe(1);

    // Wheel zoom-out when already at minSpacing & from=0 -> must also emit demand.
    emit("wheel", {
      deltaX: 0, deltaY: 120, deltaMode: 0, clientX: 200,
      preventDefault: () => undefined, stopPropagation: () => undefined,
    });
    expect(demands.length).toBe(2);
    nav.dispose();
  });

  it("emits left-edge demand when dragging right under fixLeftEdge at bar 0", () => {
    const { nav, emit } = createNavHarness(50, { from: 0, to: 49 });
    const demands: { from: number; to: number }[] = [];
    nav.onLeftEdgeDemand(r => demands.push(r));

    emit("pointerdown", { button: 0, clientX: 200 });
    emit("pointermove", { clientX: 205 }); // below 12px drag threshold
    expect(demands.length).toBe(0);
    emit("pointermove", { clientX: 220 }); // dragging right past left edge
    expect(demands.length).toBe(1);
    // Repeated moves in the same drag gesture coalesce to 1 demand until pointerup.
    emit("pointermove", { clientX: 250 });
    expect(demands.length).toBe(1);
    emit("pointerup", {});
    nav.dispose();
  });

  it("preserves user-driven drag intent across live 1s shift(1) ticks while keeping programmatic shift non-interactive", () => {
    const { nav, emit, rangeCbs } = createNavHarness(100, { from: 20, to: 99 });
    const seen: boolean[] = [];
    nav.onVisibleRange((_r, interactive) => seen.push(interactive));

    // Programmatic shift(1) when NOT dragging -> non-interactive.
    nav.shift(1);
    expect(seen[seen.length - 1]).toBe(false);

    // User holds pointer down and drags while live 1s bar fires shift(1) mid-drag!
    emit("pointerdown", { button: 0, clientX: 300 });
    nav.shift(1);
    // Continuing drag fires pointermove + range change -> MUST remain interactive=true!
    emit("pointermove", { clientX: 315 });
    for (const cb of rangeCbs) cb({ from: 10, to: 89 });
    expect(seen[seen.length - 1]).toBe(true);
    emit("pointerup", {});
    nav.dispose();
  });

  it("reveals an intuitive slice of newly prepended bars instead of hiding 100% off-screen left", () => {
    // 120 older bars prepended before old bar 0 (which moved to logical 120), visible width 60 -> reveals ~21 bars.
    const revealed = computeLeftEdgeRevealFrom(120, 120, 60);
    expect(revealed).toBeLessThan(120);
    expect(revealed).toBeGreaterThanOrEqual(0);
    expect(120 - revealed).toBe(21);

    // When only 5 older bars were prepended, clamp cleanly to bar 0 (never negative).
    expect(computeLeftEdgeRevealFrom(5, 5, 60)).toBe(0);
  });

  it("ignores pointer drags started outside the plot area (price scale or time scale) and gates reveal on explicit mark", () => {
    const { nav, emit } = createNavHarness(50, { from: 0, to: 49 });
    const demands: { from: number; to: number }[] = [];
    nav.onLeftEdgeDemand(r => demands.push(r));

    // Dragging on the bottom time axis (y=390 > plotHeight=372) must NOT trigger left-edge demand.
    emit("pointerdown", { button: 0, clientX: 200, clientY: 390 });
    emit("pointermove", { clientX: 240, clientY: 390 });
    emit("pointerup", {});
    expect(demands.length).toBe(0);

    // Dragging on the right price axis (x=820 > plotWidth=800) must NOT trigger left-edge demand.
    emit("pointerdown", { button: 0, clientX: 820, clientY: 200 });
    emit("pointermove", { clientX: 860, clientY: 200 });
    emit("pointerup", {});
    expect(demands.length).toBe(0);

    // Dragging inside the plot emits demand without prematurely arming pendingLeftEdgeReveal until caller marks it.
    emit("pointerdown", { button: 0, clientX: 200, clientY: 200 });
    emit("pointermove", { clientX: 240, clientY: 200 });
    emit("pointerup", {});
    expect(demands.length).toBe(1);
    expect(nav.consumeLeftEdgeReveal()).toBe(false);

    nav.markLeftEdgeBackfill();
    expect(nav.consumeLeftEdgeReveal()).toBe(true);
    expect(nav.consumeLeftEdgeReveal()).toBe(false);
    nav.dispose();
  });
});
