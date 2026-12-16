import React, { type ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { NumberBox } from "./SettingRows";
import { RangeBox } from "../strategy/validation/RangeBox";

describe("NumberBox and RangeBox debounce cancellation", () => {
  it("cancels pending debounce timer and resets draft/error on external value change or unmount", () => {
    vi.useFakeTimers();
    try {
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

      const onNumValue = vi.fn();
      const numHarness = createHarness(NumberBox);
      let el = numHarness.render({ label: "Capital", value: 1000, min: 10, onValue: onNumValue });
      expect(el.props.value).toBe("1000");
      el.props.onChange({ target: { value: "2500" } });
      el = numHarness.rerender();
      expect(el.props.value).toBe("2500");
      el = numHarness.render({ label: "Capital", value: 500, min: 10, onValue: onNumValue });
      vi.advanceTimersByTime(1000);
      expect(onNumValue).not.toHaveBeenCalled();
      expect(el.props.value).toBe("500");
      expect(el.props["aria-invalid"]).toBeUndefined();

      el.props.onChange({ target: { value: "1" } });
      el = numHarness.rerender();
      expect(el.props["aria-invalid"]).toBe(true);
      el = numHarness.render({ label: "Capital", value: 750, min: 10, onValue: onNumValue });
      expect(el.props.value).toBe("750");
      expect(el.props["aria-invalid"]).toBeUndefined();

      el.props.onChange({ target: { value: "900" } });
      numHarness.unmount();
      vi.advanceTimersByTime(1000);
      expect(onNumValue).not.toHaveBeenCalled();

      const onRangeVal = vi.fn();
      const onRangeTxt = vi.fn();
      const rangeHarness = createHarness(RangeBox);
      const getInput = (spanEl: ReactElement) => (spanEl.props.children as ReactElement[])[0];
      let span = rangeHarness.render({ label: "Lookback", value: 24, min: 5, onValue: onRangeVal, onRange: onRangeTxt });
      expect(getInput(span).props.value).toBe("24");
      getInput(span).props.onChange({ target: { value: "48" } });
      span = rangeHarness.rerender();
      expect(getInput(span).props.value).toBe("48");
      span = rangeHarness.render({ label: "Lookback", value: 12, min: 5, onValue: onRangeVal, onRange: onRangeTxt });
      vi.advanceTimersByTime(1000);
      expect(onRangeVal).not.toHaveBeenCalled();
      expect(onRangeTxt).not.toHaveBeenCalled();
      expect(getInput(span).props.value).toBe("12");
      getInput(span).props.onChange({target:{value:"24、48，96"}});
      expect(onRangeTxt).toHaveBeenCalledWith("24,48,96");

      getInput(span).props.onChange({ target: { value: "2" } });
      span = rangeHarness.rerender();
      expect(getInput(span).props["aria-invalid"]).toBe(true);
      span = rangeHarness.render({ label: "Lookback", value: 30, min: 5, onValue: onRangeVal, onRange: onRangeTxt });
      expect(getInput(span).props.value).toBe("30");
      expect(getInput(span).props["aria-invalid"]).toBeUndefined();

      getInput(span).props.onChange({ target: { value: "60" } });
      rangeHarness.unmount();
      vi.advanceTimersByTime(1000);
      expect(onRangeVal).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
