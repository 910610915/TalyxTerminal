import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PriceScaleMode, type IChartApiBase } from "lightweight-charts";
import {
  DEF_LOG_FORMULA,
  computeScaledLogRange,
  computeScaledPriceRange,
  fromLogPrice,
  logFormulaForPriceRange,
  priceWheelSpanFactor,
  toLogPrice,
} from "./chartViewScale";
import { ChartNavigationController, type NavigationHost } from "./chartViewNavigation";
import type { Bars } from "./bars";
import type { TimeMap } from "./timeMap";
import type { MainSeries } from "./mainSeries";

interface FakeScaleState {
  mode: PriceScaleMode;
  autoScale: boolean;
  visible: boolean;
  width: number;
  /** Emulates LWC 5.3.0 `_private__priceRange`: raw price in Normal mode, log coordinate in Logarithmic mode! */
  rawRange: { from: number; to: number };
  /** Emulates LWC 5.3.0 `_private__logFormula`, which stays frozen while autoScale === false. */
  logFormula: { logicalOffset: number; coordOffset: number };
  minMove: number;
  setVisibleRangeCalls: Array<{ from: number; to: number }>;
  applyOptionsCalls: Array<Record<string, unknown>>;
}

function makeFakeScale(init: Partial<FakeScaleState> & { priceRange: { from: number; to: number } }): FakeScaleState {
  const mode = init.mode ?? PriceScaleMode.Normal;
  const formula = init.logFormula ?? logFormulaForPriceRange(init.priceRange.from, init.priceRange.to);
  const rawRange = mode === PriceScaleMode.Logarithmic
    ? { from: toLogPrice(init.priceRange.from, formula), to: toLogPrice(init.priceRange.to, formula) }
    : { ...init.priceRange };
  return {
    mode,
    autoScale: init.autoScale ?? true,
    visible: init.visible ?? true,
    width: init.width ?? 64,
    rawRange,
    logFormula: formula,
    minMove: init.minMove ?? 0.01,
    setVisibleRangeCalls: [],
    applyOptionsCalls: [],
  };
}

function roundToMinMove(value: number, minMove: number): number {
  return Math.round(value / minMove) * minMove;
}

function makeNavHarness(options: {
  panes?: Array<{ height: number; left?: FakeScaleState; right?: FakeScaleState }>;
  totalWidth?: number;
  totalHeight?: number;
  timeScaleHeight?: number;
} = {}) {
  const panesSpec = options.panes ?? [
    { height: 300, right: makeFakeScale({ priceRange: { from: 90, to: 110 } }) },
  ];
  const totalWidth = options.totalWidth ?? 800;
  const timeScaleHeight = options.timeScaleHeight ?? 28;
  const totalHeight = options.totalHeight ?? (panesSpec.reduce((s, p) => s + p.height, 0) + timeScaleHeight);

  const listeners = new Map<string, Set<EventListener>>();
  const element = {
    clientWidth: totalWidth,
    clientHeight: totalHeight,
    getBoundingClientRect: () => ({
      left: 0,
      top: 0,
      right: totalWidth,
      bottom: totalHeight,
      width: totalWidth,
      height: totalHeight,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    }),
    addEventListener(type: string, fn: EventListener) {
      let set = listeners.get(type);
      if (!set) { set = new Set(); listeners.set(type, set); }
      set.add(fn);
    },
    removeEventListener(type: string, fn: EventListener) {
      listeners.get(type)?.delete(fn);
    },
  } as unknown as HTMLElement;

  const scaleApi = (state: FakeScaleState | undefined) => ({
    width: () => state?.width ?? 0,
    options: () => ({
      mode: state?.mode ?? PriceScaleMode.Normal,
      autoScale: state?.autoScale ?? true,
      visible: state?.visible ?? false,
    }),
    getVisibleRange: () => {
      if (!state) return null;
      if (state.mode === PriceScaleMode.Logarithmic) {
        // Exact LWC 5.3.0 behavior: converts internal log range via fromLog and rounds to minMove.
        return {
          from: roundToMinMove(fromLogPrice(state.rawRange.from, state.logFormula), state.minMove),
          to: roundToMinMove(fromLogPrice(state.rawRange.to, state.logFormula), state.minMove),
        };
      }
      return { ...state.rawRange };
    },
    setVisibleRange: (next: { from: number; to: number }) => {
      if (!state) return;
      state.setVisibleRangeCalls.push({ ...next });
      // Exact LWC 5.3.0 behavior: assigns directly to internal range WITHOUT calling toLog, and disables autoScale.
      state.autoScale = false;
      state.rawRange = { from: next.from, to: next.to };
    },
    applyOptions: (opts: Record<string, unknown>) => {
      if (!state) return;
      state.applyOptionsCalls.push(opts);
      if (typeof opts.autoScale === "boolean") state.autoScale = opts.autoScale;
      if (typeof opts.mode === "number") state.mode = opts.mode as PriceScaleMode;
    },
  });

  const timeScaleSetRange = vi.fn();
  const timeScale = {
    width: () => {
      const leftW = panesSpec[0].left?.width ?? 0;
      const rightW = panesSpec[0].right?.width ?? 0;
      return totalWidth - leftW - rightW;
    },
    height: () => timeScaleHeight,
    options: () => ({ barSpacing: 8 }),
    getVisibleLogicalRange: () => ({ from: 0, to: 100 }),
    setVisibleLogicalRange: timeScaleSetRange,
    applyOptions: vi.fn(),
    coordinateToLogical: () => 50,
    subscribeVisibleLogicalRangeChange: vi.fn(),
    unsubscribeVisibleLogicalRangeChange: vi.fn(),
  };

  const chart = {
    panes: () => panesSpec.map((p, index) => ({
      paneIndex: () => index,
      getHeight: () => p.height,
      priceScale: (side: "left" | "right") => scaleApi(side === "left" ? p.left : p.right),
    })),
    priceScale: (side: "left" | "right", paneIndex = 0) => {
      const pane = panesSpec[paneIndex];
      return scaleApi(side === "left" ? pane?.left : pane?.right);
    },
    timeScale: () => timeScale,
    applyOptions: vi.fn(),
    subscribeCrosshairMove: vi.fn(),
    unsubscribeCrosshairMove: vi.fn(),
    resize: vi.fn(),
  } as unknown as IChartApiBase<number>;

  const onPriceScaleWheel = vi.fn();
  const host: NavigationHost = {
    element,
    chart,
    getMain: () => ({}) as MainSeries,
    getBars: () => ({ time: [1, 2, 3] }) as unknown as Bars,
    getTimeMap: () => ({}) as TimeMap,
    getType: () => "candles",
    getBox: () => null,
    getApplied: () => 100,
    getPricePaneHeight: () => panesSpec[0].height,
    setAutoScale: vi.fn(),
    onPriceScaleWheel,
  };

  const nav = new ChartNavigationController(host);

  const dispatchWheel = (init: { clientX: number; clientY: number; deltaY: number; deltaX?: number; deltaMode?: number }) => {
    let prevented = false;
    let stopped = false;
    const event = {
      clientX: init.clientX,
      clientY: init.clientY,
      deltaY: init.deltaY,
      deltaX: init.deltaX ?? 0,
      deltaMode: init.deltaMode ?? 0,
      preventDefault: () => { prevented = true; },
      stopPropagation: () => { stopped = true; },
    } as unknown as WheelEvent;
    for (const fn of listeners.get("wheel") ?? []) fn(event);
    return { prevented, stopped };
  };

  const dispatchDblClick = () => {
    for (const fn of listeners.get("dblclick") ?? []) fn({} as Event);
  };

  return { nav, panesSpec, timeScaleSetRange, onPriceScaleWheel, dispatchWheel, dispatchDblClick };
}

describe("F3: price axis vertical wheel zoom (Normal, Logarithmic, Percentage/Indexed, subpanes)", () => {
  beforeEach(() => {
    vi.stubGlobal("requestAnimationFrame", () => 1);
    vi.stubGlobal("cancelAnimationFrame", () => undefined);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });
  it("computes log formula and round-trips toLogPrice / fromLogPrice for both diff >= 1 and diff < 1", () => {
    expect(logFormulaForPriceRange(100, 200)).toEqual(DEF_LOG_FORMULA);
    const small = logFormulaForPriceRange(0.001, 0.005);
    expect(small.logicalOffset).toBe(7);
    expect(small.coordOffset).toBeCloseTo(1e-7, 12);

    for (const [price, formula] of [[65000, DEF_LOG_FORMULA], [0.0032, small]] as const) {
      expect(fromLogPrice(toLogPrice(price, formula), formula)).toBeCloseTo(price, 8);
    }

    expect(priceWheelSpanFactor(-120, 0, 1)).toBeLessThan(1); // scroll up -> shrink span -> taller candles
    expect(priceWheelSpanFactor(120, 0, 1)).toBeGreaterThan(1); // scroll down -> expand span -> shorter candles

    const shrunk = computeScaledPriceRange({ from: 90, to: 110 }, 0.8)!;
    expect((shrunk.from + shrunk.to) / 2).toBeCloseTo(100, 9);
    expect(shrunk.to - shrunk.from).toBeCloseTo(16, 9);

    const logShrunk = computeScaledLogRange({ from: 5.5, to: 6.5 }, 0.8, DEF_LOG_FORMULA)!;
    expect(logShrunk.to - logShrunk.from).toBeCloseTo(0.8, 9);
  });

  it("hit-tests right/left price axes on main & subpane and excludes plot area and bottom time axis", () => {
    const mainRight = makeFakeScale({ priceRange: { from: 90, to: 110 }, width: 64 });
    const mainLeft = makeFakeScale({ priceRange: { from: 10, to: 20 }, width: 50 });
    const subRight = makeFakeScale({ priceRange: { from: 0, to: 100 }, width: 64 });
    const h = makeNavHarness({
      panes: [
        { height: 240, left: mainLeft, right: mainRight },
        { height: 120, right: subRight },
      ],
      totalWidth: 800,
      timeScaleHeight: 28,
    });

    // Main pane right axis (x=760, y=100): zooms in (scroll up shrinks span).
    const resMainRight = h.dispatchWheel({ clientX: 760, clientY: 100, deltaY: -120 });
    expect(resMainRight.prevented).toBe(true);
    expect(resMainRight.stopped).toBe(true);
    expect(mainRight.autoScale).toBe(false);
    expect(mainRight.rawRange.to - mainRight.rawRange.from).toBeLessThan(20);
    expect(h.onPriceScaleWheel).toHaveBeenCalledWith(0, "right");

    // Main pane left axis (x=20, y=100): zooms out (scroll down expands span).
    const resMainLeft = h.dispatchWheel({ clientX: 20, clientY: 100, deltaY: 120 });
    expect(resMainLeft.prevented).toBe(true);
    expect(mainLeft.rawRange.to - mainLeft.rawRange.from).toBeGreaterThan(10);
    expect(h.onPriceScaleWheel).toHaveBeenCalledWith(0, "left");

    // Subpane right axis (x=760, y=300): zooms subpane scale only.
    const resSubRight = h.dispatchWheel({ clientX: 760, clientY: 300, deltaY: -120 });
    expect(resSubRight.prevented).toBe(true);
    expect(subRight.rawRange.to - subRight.rawRange.from).toBeLessThan(100);
    expect(h.onPriceScaleWheel).toHaveBeenCalledWith(1, "right");

    // Bottom time axis under right price scale (x=760, y=375): NOT a price axis hit.
    const callsBefore = h.onPriceScaleWheel.mock.calls.length;
    h.dispatchWheel({ clientX: 760, clientY: 375, deltaY: -120 });
    expect(h.onPriceScaleWheel.mock.calls.length).toBe(callsBefore);

    // Plot area (x=400, y=100): NOT a price axis hit.
    h.dispatchWheel({ clientX: 400, clientY: 100, deltaY: -120 });
    expect(h.onPriceScaleWheel.mock.calls.length).toBe(callsBefore);

    h.nav.dispose();
  });

  it("scales Logarithmic mode monotonically without LWC 5.3.0 setVisibleRange jump on large and sub-1 prices", () => {
    // Case A: standard prices (BTC 60,000 .. 70,000, diff >= 1)
    const btcScale = makeFakeScale({
      mode: PriceScaleMode.Logarithmic,
      priceRange: { from: 60000, to: 70000 },
      minMove: 0.1,
    });
    const hA = makeNavHarness({ panes: [{ height: 300, right: btcScale }] });
    let prevSpan = btcScale.rawRange.to - btcScale.rawRange.from;
    for (let i = 0; i < 6; i++) {
      hA.dispatchWheel({ clientX: 760, clientY: 120, deltaY: -120 });
      const nextSpan = btcScale.rawRange.to - btcScale.rawRange.from;
      // Strictly monotonic decrease in log span; no sudden jump to 60,000 in log space!
      expect(nextSpan).toBeLessThan(prevSpan);
      expect(nextSpan).toBeGreaterThan(prevSpan * 0.7);
      // Converted back via fromLog, visible price stays tightly centered around sqrt(60000*70000).
      const visFrom = fromLogPrice(btcScale.rawRange.from, btcScale.logFormula);
      const visTo = fromLogPrice(btcScale.rawRange.to, btcScale.logFormula);
      expect(visFrom).toBeGreaterThan(60000);
      expect(visTo).toBeLessThan(70000);
      prevSpan = nextSpan;
    }
    // Scrolling back down expands span strictly monotonically.
    for (let i = 0; i < 6; i++) {
      hA.dispatchWheel({ clientX: 760, clientY: 120, deltaY: 120 });
      const nextSpan = btcScale.rawRange.to - btcScale.rawRange.from;
      expect(nextSpan).toBeGreaterThan(prevSpan);
      prevSpan = nextSpan;
    }
    hA.nav.dispose();

    // Case B: small prices (0.002 .. 0.006, diff < 1) with frozen non-default _logFormula.
    const smallScale = makeFakeScale({
      mode: PriceScaleMode.Logarithmic,
      priceRange: { from: 0.002, to: 0.006 },
      minMove: 0.00001,
    });
    const hB = makeNavHarness({ panes: [{ height: 300, right: smallScale }] });
    let smallSpan = smallScale.rawRange.to - smallScale.rawRange.from;
    for (let i = 0; i < 5; i++) {
      hB.dispatchWheel({ clientX: 760, clientY: 120, deltaY: -120 });
      const nextSpan = smallScale.rawRange.to - smallScale.rawRange.from;
      expect(nextSpan).toBeLessThan(smallSpan);
      expect(nextSpan).toBeGreaterThan(smallSpan * 0.7);
      smallSpan = nextSpan;
    }
    // Double-click clears cached formula cleanly.
    hB.dispatchDblClick();
    hB.nav.dispose();

    // Case C: frozen _logFormula mismatch recovery (L_real = 4 frozen while visible diff < 1 -> guess L = 5).
    const frozenLower = makeFakeScale({
      mode: PriceScaleMode.Logarithmic,
      autoScale: false,
      priceRange: { from: 100.1, to: 100.5 },
      logFormula: DEF_LOG_FORMULA,
      minMove: 0.01,
    });
    const hC = makeNavHarness({ panes: [{ height: 300, right: frozenLower }] });
    hC.dispatchWheel({ clientX: 760, clientY: 120, deltaY: -120 });
    const visCFrom = fromLogPrice(frozenLower.rawRange.from, frozenLower.logFormula);
    const visCTo = fromLogPrice(frozenLower.rawRange.to, frozenLower.logFormula);
    expect(visCFrom).toBeGreaterThan(100.1);
    expect(visCTo).toBeLessThan(100.5);
    hC.nav.dispose();

    // Case D: frozen _logFormula mismatch in opposite direction (L_real = 10 frozen while zoomed out to diff >= 1,
    // causing initial probe with L = 4 to round to 0 under minMove=1e-4 -> recovers L = 10 cleanly!).
    const frozenHigher = makeFakeScale({
      mode: PriceScaleMode.Logarithmic,
      autoScale: false,
      priceRange: { from: 0.001, to: 2.0 },
      logFormula: { logicalOffset: 10, coordOffset: 1e-10 },
      minMove: 1e-4,
    });
    const hD = makeNavHarness({ panes: [{ height: 300, right: frozenHigher }] });
    hD.dispatchWheel({ clientX: 760, clientY: 120, deltaY: -120 });
    const visDFrom = fromLogPrice(frozenHigher.rawRange.from, frozenHigher.logFormula);
    const visDTo = fromLogPrice(frozenHigher.rawRange.to, frozenHigher.logFormula);
    expect(visDFrom).toBeGreaterThan(0.001);
    expect(visDTo).toBeLessThan(2.0);
    hD.nav.dispose();
  });

  it("ignores invisible axes (visible: false) even when width > 0 on subpanes", () => {
    const hiddenLeft = makeFakeScale({ priceRange: { from: 0, to: 10 }, width: 50, visible: false });
    const visibleRight = makeFakeScale({ priceRange: { from: 90, to: 110 }, width: 64, visible: true });
    const h = makeNavHarness({ panes: [{ height: 300, left: hiddenLeft, right: visibleRight }] });
    h.dispatchWheel({ clientX: 20, clientY: 120, deltaY: -120 });
    expect(hiddenLeft.setVisibleRangeCalls).toHaveLength(0);
    expect(h.onPriceScaleWheel).not.toHaveBeenCalled();
    h.nav.dispose();
  });

  it("consumes wheel events and no-ops in Percentage and IndexedTo100 modes without leaking to timeScale", () => {
    for (const mode of [PriceScaleMode.Percentage, PriceScaleMode.IndexedTo100]) {
      const scale = makeFakeScale({ mode, priceRange: { from: -10, to: 20 } });
      const h = makeNavHarness({ panes: [{ height: 300, right: scale }] });
      const res = h.dispatchWheel({ clientX: 760, clientY: 120, deltaY: -120 });
      expect(res.prevented).toBe(true);
      expect(res.stopped).toBe(true);
      expect(scale.setVisibleRangeCalls).toHaveLength(0);
      expect(scale.autoScale).toBe(true);
      expect(h.onPriceScaleWheel).not.toHaveBeenCalled();
      expect(h.timeScaleSetRange).not.toHaveBeenCalled();
      h.nav.dispose();
    }
  });
});
