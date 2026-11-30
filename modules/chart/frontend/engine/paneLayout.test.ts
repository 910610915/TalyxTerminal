import { expect, it, vi } from "vitest";
import { PaneLayout } from "./paneLayout";

it("moves the indicator legend as its divider moves without a feed or pointer update", () => {
  let changed = () => {};
  const observed = new Set<HTMLElement>();
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback: () => void) { changed = callback; }
    observe(element: HTMLElement) { observed.add(element); }
    disconnect() { observed.clear(); }
  });
  let y = 360, h = 140;
  const element = (read: () => number, height = () => 300) => ({ getBoundingClientRect: () => ({ top: read(), height: height() }) } as HTMLElement);
  const parent = element(() => 100), indicator = element(() => y, () => h), update = vi.fn();
  const layout = new PaneLayout(parent, update);
  try {
    layout.set(new Map([["price", parent], ["rsi", indicator]]));
    expect(observed.has(indicator)).toBe(true);
    expect(update.mock.lastCall![0].get("rsi")).toEqual({ top: 260, height: 140 });
    y = 288; h = 212;
    changed();
    expect(update.mock.lastCall![0].get("rsi")).toEqual({ top: 188, height: 212 });
  } finally {
    layout.dispose();
    vi.unstubAllGlobals();
  }
  expect(observed.size).toBe(0);
});
