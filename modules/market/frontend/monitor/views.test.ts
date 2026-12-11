import { describe, expect, it } from "vitest";
import { grid, leaves, reconcile } from "./layout";
import { aggregate } from "./periods";
import { indexAt, overlapping } from "./timeLink";
import type { Bar } from "./types";
import { periodOf, restoreViews, setPeriod, slotTree, splitRatios } from "./views";

const day = Date.parse("2026-12-11T09:30:00+08:00");
const t = (m:number) => day + m*60000;
const minutes: Bar[] = Array.from({length:240}, (_,i) => [t(i < 120 ? i : i+90), 1,2,1,2,100]);
describe("monitor layout sync", () => {
  it("links only to the containing bar, including the first bar after lunch and close", () => {
    for (const period of [0,1,5,15,30,60] as const) {
      const bars = aggregate(minutes,period);
      for (const [time] of minutes) {
        const index = indexAt(bars,period,time);
        expect(bars[index][0]).toBeLessThanOrEqual(time);
        expect(bars[index][0] + Math.max(1,period)*60000).toBeGreaterThan(time);
      }
      for (const minute of [-1,120,199,209,330]) expect(indexAt(bars,period,t(minute))).toBe(-1);
    }
    expect(indexAt([minutes[0],minutes[2]],1,t(1))).toBe(-1);
  });
  it("maps ranges to all overlapping candles without counting the lunch break", () => {
    const bars = aggregate(minutes,15);
    expect(overlapping(bars,15,t(118),t(211))).toEqual({from:6.5,to:8.5});
    expect(overlapping(bars,15,t(120),t(210))).toBeNull();
    expect(overlapping(bars,15,t(15),t(30))).toEqual({from:.5,to:1.5});
  });
  it("keeps a dragged multi-stock layout and stock periods separate from saved single-stock slots", () => {
    const tree = grid(["a","b","c"],2);
    const before = JSON.stringify(tree);
    const multi = setPeriod(restoreViews(tree),"a",30,tree);
    const single = setPeriod({...multi,single:true,symbol:"c"},"0",5,tree);
    const split = slotTree(single);
    if ("tabs" in split) throw Error("expected split");
    split.ratio = .65;
    const saved = restoreViews(tree,JSON.parse(JSON.stringify({...single,ratios:splitRatios(single,split)})));
    expect(slotTree(saved)).toEqual(split);
    expect(periodOf(saved,"0")).toBe(5);
    expect(leaves(slotTree({...saved,count:6}))).toHaveLength(6);
    expect(periodOf({...saved,single:false},"a")).toBe(30);
    expect(JSON.stringify(tree)).toBe(before);
    expect(restoreViews(reconcile(tree,["b"]),saved).symbol).toBe("b");
    expect(restoreViews(reconcile(tree,[]),saved).single).toBe(false);
  });
  it("only propagates new periods to visible panes when interval sync is on", () => {
    const tree = grid(["a","b","c"],2);
    const v = restoreViews(tree);
    v.separate.interval = true;
    expect(setPeriod(v,"b",5,tree).byStock).toEqual({a:5,b:5});
    v.single = true;
    expect(setPeriod(v,"0",30,tree).slots).toEqual([30,5,15,60,30,0]);
    v.together.interval = true;
    expect(setPeriod(v,"0",30,tree).slots).toEqual([30,30,30,30,30,0]);
  });
});
