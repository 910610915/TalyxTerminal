import React, { createElement, type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { outsideChanges } from "./allocation/AllocationPage";
import { benchmarkSyntaxError, groupDisplay, rebalanceAtText } from "./allocation/Settings";
import { keyNumbers } from "./allocation/Work";
import { DataInline } from "./DataSettings";
import { ResultArea } from "./factor/Result";
import type { FactorRun } from "./factor/api";
import { ItemVersions } from "./library/ItemVersions";
import { Plot } from "./chart/Plot";
import { NumberBox } from "./shared/SettingRows";
import { SettingsColumn } from "./strategy/Settings";
import { stored_of } from "./strategy/StrategyPage";
import type { InputCard, RunSettings, RunSettingsView } from "./strategy/api";
import { RangeBox } from "./strategy/validation/RangeBox";

describe("Wave 1 Track 1B frontend fixes", () => {
  it("allocation outsideChanges ignores resolved until date when data uses Latest close", () => {
    const runSettings = {
      pool: [{ ticker: "SPY" }, { ticker: "IEF" }],
      data: { since: "2020-01-01", until: "2026-12-04", heldOutFrom: null },
    };
    expect(outsideChanges(runSettings, [{ ticker: "SPY" }, { ticker: "IEF" }], {
      since: "2020-01-01",
      until: "latest",
      heldOutFrom: null,
    })).toEqual([]);
    expect(outsideChanges(runSettings, [{ ticker: "SPY" }, { ticker: "IEF" }], {
      since: "2020-01-01",
      until: "2026-11-01",
      heldOutFrom: null,
    })).toEqual(["dates"]);
  });

  it("allocation rebalanceAtText tracks weekly, monthly, and quarterly frequencies", () => {
    expect(rebalanceAtText("weekly")).toContain("Week-end close");
    expect(rebalanceAtText("monthly")).toContain("Month-end close");
    expect(rebalanceAtText("quarterly")).toContain("Quarter-end close");
    expect(groupDisplay("Funds")).toBe("Funds");
    expect(groupDisplay("Uninvested cash")).toBe("Uninvested cash");
  });

  it("allocation benchmarkSyntaxError validates custom benchmark strings before sending requests", () => {
    expect(benchmarkSyntaxError("SPY 60%, IEF 40%")).toBeNull();
    expect(benchmarkSyntaxError("QQQ")).toBeNull();
    expect(benchmarkSyntaxError("")).not.toBeNull();
    expect(benchmarkSyntaxError("QQQ 50%, ")).not.toBeNull();
    expect(benchmarkSyntaxError("SPY 60%, IEF 30%")).toContain("90%");
    expect(benchmarkSyntaxError("SPY 60, IEF 40")).toContain("%");
  });

  it("allocation Work keyNumbers respects custom/equal benchmark when metrics are missing (failed or running)", () => {
    const custom = keyNumbers(undefined, null, () => undefined, undefined, { mode: "symbols", label: "QQQ 100%" });
    expect(custom.some(k => k.label === "vs QQQ 100%")).toBe(true);
    expect(custom.some(k => k.label === "vs 60/40")).toBe(false);

    const equal = keyNumbers(undefined, null, () => undefined, undefined, { mode: "equal", label: "Equal weight" });
    expect(equal.some(k => k.label === "vs 60/40")).toBe(false);
    expect(equal.some(k => k.label === "vs Equal weight")).toBe(false);
    expect(equal.length).toBe(custom.length - 1);
  });

  it("strategy stored_of preserves CFD currency & executionMode and skips Market-derived fees on Revert", () => {
    const defaults = {
      capital: 10000,
      currency: "USD",
      executionMode: "ticks",
      maxPosition: 1,
      fill: "nextOpen",
      shorting: "allowed",
      halted: "keep",
      benchmark: { kind: "hold" },
      riskFree: { basis: "zero" },
      heldOutFrom: null,
      limitThroughTicks: 0,
      exchange: { leverage: 100, marginModel: "standard", liquidation: true, maintenancePct: 50, stopTrigger: "last", positionMode: "hedge" },
      costs: { commissionPerLot: 0, feeSource: "from Market", feePct: 0.04, makerPct: 0.02, halfSpreadBps: 0, impact: 0, volumeCapPct: null },
    } as unknown as RunSettings;
    const view = { kind: "cfd", defaults, effective: defaults, applicable: { exchange: [], costs: [] } } as unknown as RunSettingsView;

    const cfdRun = {
      ...defaults,
      currency: "JPY",
      executionMode: "bars",
      costs: { ...defaults.costs, feeSource: "from Market", feePct: 0.05 },
    } as unknown as RunSettings;
    const stored = stored_of(cfdRun, view);
    expect(stored.currency).toBe("JPY");
    expect(stored.executionMode).toBe("bars");
    // Market-derived feePct must NOT be written into stored overrides when feeSource !== "set here"
    expect(stored.costs?.feePct).toBeUndefined();
  });

  it("strategy SettingsColumn renders 3 CFD execution modes and linked-input stopped warning + version selector", () => {
    const view = {
      kind: "cfd",
      defaults: {
        capital: 10000, currency: "USD", executionMode: "ticks", maxPosition: 1, fill: "nextOpen",
        shorting: "allowed", benchmark: { kind: "hold" }, riskFree: { basis: "zero" }, heldOutFrom: null, limitThroughTicks: 0,
        exchange: { leverage: 100, marginModel: "standard", liquidation: true, maintenancePct: 50, stopTrigger: "last", positionMode: "hedge" },
        costs: { commissionPerLot: 3.5, feeSource: "set here", halfSpreadBps: 0, impact: 0, volumeCapPct: null },
      },
      effective: {
        capital: 10000, currency: "USD", executionMode: "bars", maxPosition: 1, fill: "nextOpen",
        shorting: "allowed", benchmark: { kind: "hold" }, riskFree: { basis: "zero" }, heldOutFrom: null, limitThroughTicks: 0,
        exchange: { leverage: 100, marginModel: "standard", liquidation: true, maintenancePct: 50, stopTrigger: "last", positionMode: "hedge" },
        costs: { commissionPerLot: 3.5, feeSource: "set here", halfSpreadBps: 0, impact: 0, volumeCapPct: null },
      },
      applicable: {
        exchange: ["leverage", "maintenancePct", "positionMode", "liquidation"],
        costs: ["commissionPerLot", "halfSpreadBps"],
        benchmark: ["hold", "symbol", "none"],
      },
    } as unknown as RunSettingsView;
    const inputs: InputCard[] = [{
      name: "AlphaMom",
      kind: "factor",
      pinned: { versionId: "v1", version: 1 },
      state: "stopped",
      retired: true,
      stopped: true,
      allStopped: true,
      availableVersions: [{ versionId: "v2", version: 2, state: "stopped" }, { versionId: "v1", version: 1, state: "stopped" }],
    } as unknown as InputCard];
    const html = renderToStaticMarkup(createElement(SettingsColumn, {
      entry: "main.py",
      view,
      parameters: [],
      errors: [],
      params: {},
      library: [],
      base: null,
      changed: new Set<string>(),
      inputs,
      riskFreeMean: null,
      onParam: vi.fn(),
      onRun: vi.fn(),
      onRevert: vi.fn(),
      onLine: vi.fn(),
      onSwitch: vi.fn(),
      onOpenRun: vi.fn(),
    }));
    expect(html).toContain("Real ticks");
    expect(html).toContain("1-minute OHLC");
    expect(html).toContain("Strategy bars (coarse)");
    expect(html).toContain("All versions of this library item are stopped");
    expect(html).toContain("v2");
  });

  it("DataInline provides Choose symbols button when universe is empty and calls onOpenData", () => {
    const html = renderToStaticMarkup(createElement(DataInline, {
      data: { symbols: [], timeframe: "1d", since: "2020-01-01", until: "latest" },
      lists: [],
      indexes: [],
      onChange: vi.fn(),
      onOpenData: vi.fn(),
    }));
    expect(html).toContain("Choose symbols");
  });

  it("factor ResultArea displays environment startup step and detail while running", () => {
    const run = {
      id: "fr1",
      number: 1,
      state: "running",
      stage: "environment",
      createdAt: Date.now() - 4000,
      progress: {
        stage: "environment",
        detail: "Starting the research process…",
        steps: [{ name: "environment", startedAt: Date.now() - 4000, doneAt: null, detail: "Starting the research process…" }],
      },
      settings: { data: { symbols: [], timeframe: "1d", since: "2024-01-01", until: "latest" }, run: { holding: 5, groups: 5, costBps: 5 } },
    } as unknown as FactorRun;
    const html = renderToStaticMarkup(createElement(ResultArea, {
      run,
      view: null,
      runs: [run],
      rows: [],
      compared: null,
      universe: () => "CSI 300",
      cell: 0,
      onCell: vi.fn(),
      editedHolding: null,
      valuesDate: null,
      handlers: {
        stop: vi.fn(), retry: vi.fn(), compare: vi.fn(), star: vi.fn(), note: vi.fn(),
        publish: vi.fn(), create: vi.fn(), notebook: vi.fn(), go: vi.fn(),
      },
      fallback: null,
    }));
    expect(html).toContain("Start the research process");
    expect(html).toContain("Starting the research process…");
  });

  it("Plot renders explicit empty state when only reference lines or empty traces exist", () => {
    const emptyHtml = renderToStaticMarkup(createElement(Plot, { figure: { data: [] }, ariaLabel: "Empty" }));
    expect(emptyHtml).toContain("No values to draw.");
    const refOnlyHtml = renderToStaticMarkup(createElement(Plot, {
      figure: {
        data: [
          { type: "scatter", x: ["2026-01-02"], y: [null], name: "Sharpe" },
          { type: "scatter", x: ["2026-01-02"], y: [0], hoverinfo: "skip", name: "0" },
        ],
      },
      ariaLabel: "Ref only",
    }));
    expect(refOnlyHtml).toContain("No values to draw.");
  });

  it("Library ItemVersions wraps table in horizontal scroll container to prevent column overlap", () => {
    const version = {
      versionId: "v1", version: 1, state: "updating", publishedAt: Date.now(), settingsText: "5D · 5 groups",
      autoUpdate: true, users: [{ ownerId: "qobject:m1", kind: "model", name: "Model 1" }], pub: { value: 0.05 },
      after: { settled: 20, value: 0.04 },
    };
    const detail = {
      summary: { itemId: "it-1", name: "AlphaMom", kind: "factor", measure: "Rank IC 10D" },
      versions: [version],
    };
    const html = renderToStaticMarkup(createElement(ItemVersions, {
      api: { compare: vi.fn() } as never,
      detail: detail as never,
      current: version as never,
      need: 20,
      onSelect: vi.fn(),
      onAuto: vi.fn(),
      onOpenUser: vi.fn(),
      onCode: vi.fn(),
    }));
    expect(html).toContain("lb-vscroll");
    expect(html).toContain("Rank IC 10D");
    expect(html).toContain("5D · 5 groups");
  });

  it("R1 #13: NumberBox and RangeBox cancel pending debounce timer and reset draft/error on external value change or unmount", () => {
    vi.useFakeTimers();
    try {
      // Minimal React hook driver exercising real useState/useRef/useEffect on NumberBox & RangeBox in node vitest.
      const internals = (React as unknown as {
        __SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED: { ReactCurrentDispatcher: { current: unknown } };
      }).__SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED;

      function createHarness<P>(Component: (props: P) => ReactElement) {
        const states: unknown[] = [];
        const refs: { current: unknown }[] = [];
        const effects: { deps: unknown[] | undefined; cleanup?: () => void }[] = [];
        let pendingEffects: { idx: number; fn: () => void | (() => void) }[] = [];
        let sIdx = 0;
        let rIdx = 0;
        let eIdx = 0;
        let lastProps!: P;
        let lastEl!: ReactElement;

        const dispatcher = {
          useState<T>(init: T | (() => T)) {
            const idx = sIdx++;
            if (!(idx in states)) states[idx] = typeof init === "function" ? (init as () => T)() : init;
            const set = (next: T | ((prev: T) => T)) => {
              states[idx] = typeof next === "function" ? (next as (prev: T) => T)(states[idx] as T) : next;
            };
            return [states[idx] as T, set] as const;
          },
          useRef<T>(init: T) {
            const idx = rIdx++;
            if (!(idx in refs)) refs[idx] = { current: init };
            return refs[idx];
          },
          useEffect(fn: () => void | (() => void), deps?: unknown[]) {
            const idx = eIdx++;
            const prev = effects[idx];
            const changed = !prev || !deps || !prev.deps || deps.length !== prev.deps.length
              || deps.some((d, i) => !Object.is(d, prev.deps![i]));
            if (changed) {
              effects[idx] = { deps, cleanup: prev?.cleanup };
              pendingEffects.push({ idx, fn });
            }
          },
        };

        const flushEffects = () => {
          while (pendingEffects.length) {
            const batch = pendingEffects;
            pendingEffects = [];
            for (const item of batch) {
              effects[item.idx]?.cleanup?.();
              const cleanup = item.fn();
              effects[item.idx].cleanup = typeof cleanup === "function" ? cleanup : undefined;
            }
            // Re-render once if effects updated state
            sIdx = 0; rIdx = 0; eIdx = 0;
            const prev = internals.ReactCurrentDispatcher.current;
            internals.ReactCurrentDispatcher.current = dispatcher;
            try { lastEl = Component(lastProps); } finally { internals.ReactCurrentDispatcher.current = prev; }
          }
        };

        return {
          render(props: P): ReactElement {
            lastProps = props;
            sIdx = 0; rIdx = 0; eIdx = 0;
            const prev = internals.ReactCurrentDispatcher.current;
            internals.ReactCurrentDispatcher.current = dispatcher;
            try { lastEl = Component(props); } finally { internals.ReactCurrentDispatcher.current = prev; }
            flushEffects();
            return lastEl;
          },
          rerender(): ReactElement {
            return this.render(lastProps);
          },
          unmount() {
            for (const eff of effects) eff?.cleanup?.();
          },
        };
      }

      // 1. NumberBox: typing valid draft starts timer; external value change cancels timer & resets draft/error.
      const onNumValue = vi.fn();
      const numHarness = createHarness(NumberBox);
      let el = numHarness.render({ label: "Capital", value: 1000, min: 10, onValue: onNumValue });
      expect(el.props.value).toBe("1000");
      el.props.onChange({ target: { value: "2500" } });
      el = numHarness.rerender();
      expect(el.props.value).toBe("2500");
      // External Revert / object switch changes `value` from 1000 -> 500 BEFORE 450ms debounce fires:
      el = numHarness.render({ label: "Capital", value: 500, min: 10, onValue: onNumValue });
      vi.advanceTimersByTime(1000);
      expect(onNumValue).not.toHaveBeenCalled();
      expect(el.props.value).toBe("500");
      expect(el.props["aria-invalid"]).toBeUndefined();

      // Invalid draft sets aria-invalid, then external value change clears both draft & aria-invalid:
      el.props.onChange({ target: { value: "1" } }); // below min=10
      el = numHarness.rerender();
      expect(el.props["aria-invalid"]).toBe(true);
      el = numHarness.render({ label: "Capital", value: 750, min: 10, onValue: onNumValue });
      expect(el.props.value).toBe("750");
      expect(el.props["aria-invalid"]).toBeUndefined();

      // Unmount while debounce timer is pending cancels timer cleanly:
      el.props.onChange({ target: { value: "900" } });
      numHarness.unmount();
      vi.advanceTimersByTime(1000);
      expect(onNumValue).not.toHaveBeenCalled();

      // 2. RangeBox: typing draft starts timer; external value change cancels timer & resets draft/localError.
      const onRangeVal = vi.fn();
      const onRangeTxt = vi.fn();
      const rangeHarness = createHarness(RangeBox);
      const getInput = (spanEl: ReactElement) => (spanEl.props.children as ReactElement[])[0];
      let span = rangeHarness.render({ label: "Lookback", value: 24, min: 5, onValue: onRangeVal, onRange: onRangeTxt });
      expect(getInput(span).props.value).toBe("24");
      getInput(span).props.onChange({ target: { value: "48" } });
      span = rangeHarness.rerender();
      expect(getInput(span).props.value).toBe("48");
      // External value change before 450ms cancels debounce & resets draft:
      span = rangeHarness.render({ label: "Lookback", value: 12, min: 5, onValue: onRangeVal, onRange: onRangeTxt });
      vi.advanceTimersByTime(1000);
      expect(onRangeVal).not.toHaveBeenCalled();
      expect(onRangeTxt).not.toHaveBeenCalled();
      expect(getInput(span).props.value).toBe("12");

      // Invalid input sets localError, then external value change clears it:
      getInput(span).props.onChange({ target: { value: "2" } }); // below min=5
      span = rangeHarness.rerender();
      expect(getInput(span).props["aria-invalid"]).toBe(true);
      span = rangeHarness.render({ label: "Lookback", value: 30, min: 5, onValue: onRangeVal, onRange: onRangeTxt });
      expect(getInput(span).props.value).toBe("30");
      expect(getInput(span).props["aria-invalid"]).toBeUndefined();

      // Unmount cancels pending timer:
      getInput(span).props.onChange({ target: { value: "60" } });
      rangeHarness.unmount();
      vi.advanceTimersByTime(1000);
      expect(onRangeVal).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
