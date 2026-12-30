/* A new window of bars leaves no indicator row lined up with the old one (the walkthrough's crash on backfill and on a
   symbol switch read old rows at new bar positions). */
import { describe, expect, it } from "vitest";
import { ChartFeed } from "./feed";

const bars = (times: number[]) => ({ type: "bars" as const, op: "replace" as const, replay: false, priceFormat: { precision: 2, minMove: 0.01 },
  time: times, closeTime: times.map(time => time + 60_000), open: times.map(() => 1), high: times.map(() => 2), low: times.map(() => 0.5), close: times.map(() => 1.5), volume: times.map(() => 10) });

describe("ChartFeed", () => {
  it("places a research window only after its last chunk brings the fourth candle", () => {
    const feed = new ChartFeed(), complete: boolean[] = [];
    feed.listen(event => { if (event.kind === "bars" && event.replace) complete.push(feed.completeWindow); });
    feed.takeBars({ ...bars([0, 60_000]), windowRows: 4 });
    feed.takeBars({ ...bars([120_000]), op: "append" });
    feed.takeBars({ ...bars([180_000]), op: "append" });
    expect(complete).toEqual([false, true]);
    expect(feed.bars.time).toEqual([0, 60_000, 120_000, 180_000]);
  });
  it("moves indicator rows in place to their bars in a new window, and fills the same object on the indicator's replace", () => {
    const feed = new ChartFeed();
    feed.takeBars(bars([60_000, 120_000]));
    feed.takeIndicator({ type: "indicator", instanceId: "rsi", op: "replace", replay: false, meta: [{ id: "p", kind: "plot" }], time: [60_000, 120_000], values: { p: [40, 50] }, colors: { p: ["red", "blue"] } });
    const held = feed.indicators.get("rsi")!;
    feed.takeBars(bars([0, 60_000, 120_000]));
    expect(held.values.p).toEqual([undefined, 40, 50]);
    expect(held.colors.p).toEqual([undefined, "red", "blue"]);
    expect(held.meta).toEqual([{ id: "p", kind: "plot" }]);
    feed.takeBars(bars([0, 30_000, 120_000]));  // a bar the new window lacks takes its row along
    expect(held.values.p).toEqual([undefined, undefined, 50]);
    feed.takeIndicator({ type: "indicator", instanceId: "rsi", op: "replace", replay: false, time: [0, 60_000, 120_000], values: { p: [30, 40, 50] }, colors: {} });
    expect(feed.indicators.get("rsi")).toBe(held);
    expect(held.values.p).toEqual([30, 40, 50]);
  });

  it("folds an indicator's drawing changes into its drawings: changed in place, new on top, gone removed", () => {
    const feed = new ChartFeed();
    feed.takeBars(bars([60_000, 120_000]));
    const box = (id: number, top: number) => ({ id, top }) as never;
    const none = { lines: [], labels: [], polylines: [], linefills: [], tables: [] };
    feed.takeIndicator({ type: "indicator", instanceId: "svp", op: "replace", replay: false, meta: [], time: [60_000], values: {}, colors: {}, drawings: { ...none, boxes: [box(1, 5), box(2, 6), box(3, 7)] } });
    const events: unknown[] = [];
    feed.listen(event => events.push(event));
    feed.takeIndicator({ type: "indicator", instanceId: "svp", op: "update", replay: false, time: [120_000], values: {}, colors: {}, drawingChanges: { boxes: { set: [box(2, 9), box(4, 8)], drop: [1] } } });
    expect(feed.indicators.get("svp")!.drawings).toEqual({ ...none, boxes: [box(2, 9), box(3, 7), box(4, 8)] });
    expect(events).toEqual([{ kind: "indicator", id: "svp", rebuild: false, drawings: true, from: 1 }]);
  });

  it("drops everything of the old series on reset", () => {
    const feed = new ChartFeed();
    feed.takeBars(bars([60_000]));
    feed.takeIndicator({ type: "indicator", instanceId: "bb", op: "replace", replay: false, meta: [], time: [60_000], values: { u: [3] }, colors: {} });
    const events: unknown[] = [];
    feed.listen(event => events.push(event));
    feed.reset(7);
    expect([feed.bars.time.length, feed.loaded, feed.indicators.get("bb")!.values]).toEqual([0, false, {}]);
    expect(events).toEqual([{ kind: "bars", replace: true }]);
  });

  it("holds the stream's items as the old series' until the stream sends the document that brought the new one", () => {
    const feed = new ChartFeed();
    feed.streamReached(4);
    feed.reset(6);
    expect(feed.current).toBe(false);
    feed.streamReached(5);
    expect(feed.current).toBe(false);
    feed.streamReached(6);
    expect(feed.current).toBe(true);
  });

  it("ignores forming updates and non-replace bar deltas before the window replace arrives", () => {
    const feed = new ChartFeed();
    const events: unknown[] = [];
    feed.listen(event => events.push(event));
    feed.takeUpdate({ type: "update", bar: { time: 60_000, closeTime: 120_000, open: 1, high: 2, low: 0.5, close: 1.5, volume: 10 } });
    feed.takeBars({ ...bars([60_000]), op: "append" });
    expect(feed.loaded).toBe(false);
    expect(feed.bars.time).toEqual([]);
    expect(events).toEqual([]);

    feed.takeBars(bars([60_000]));
    feed.reset(2);
    events.length = 0;
    feed.takeUpdate({ type: "update", bar: { time: 120_000, closeTime: 180_000, open: 1, high: 2, low: 0.5, close: 1.5, volume: 10 } });
    expect(feed.loaded).toBe(false);
    expect(feed.bars.time).toEqual([]);
    expect(events).toEqual([]);
  });

  it("trims beyond 50,000 bars while preserving Pine drawings with barIndexOffset", () => {
    const feed = new ChartFeed();
    const events: string[] = [];
    feed.listen(ev => events.push(`${ev.kind}:${"replace" in ev ? ev.replace : ""}`));
    const n = 50_000;
    const arr = Array.from({ length: n }, (_, i) => i * 60_000);
    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [...arr], closeTime: [...arr], open: [...arr], high: [...arr], low: [...arr], close: [...arr], volume: [...arr],
    });
    const baseLine = { id: 1, x1: n - 2, y1: 10, x2: n - 1, y2: 12, xloc: "bar_index", extend: "none", color: "#00FF00FF", style: "solid", width: 1 };
    feed.takeIndicator({
      type: "indicator", instanceId: "draw1", op: "replace", replay: false, meta: [],
      time: [...arr], values: {}, colors: {}, barIndexOffset: 0,
      drawings: { lines: [baseLine], labels: [], boxes: [], polylines: [], linefills: [], tables: [] },
    });
    feed.takeBars({
      type: "bars", op: "append", replay: false,
      time: [n * 60_000, (n + 1) * 60_000], closeTime: [0, 0], open: [1, 2], high: [1, 2], low: [1, 2], close: [1, 2], volume: [1, 2],
    });
    expect(feed.bars.time.length).toBe(50_000);
    expect(feed.bars.time[0]).toBe(2 * 60_000);
    expect(feed.hasMoreBefore).toBe(true);
    expect(feed.limitReached).toBe(false);
    expect(events.at(-1)).toBe("bars:true");

    const drawData = feed.indicators.get("draw1")!;
    expect(drawData.drawings).not.toBeNull();
    expect(drawData.barIndexOffset).toBe(2);
    const addedLine = { ...baseLine, id: 2, x1: n, x2: n + 1 };
    feed.takeIndicator({
      type: "indicator", instanceId: "draw1", op: "append", replay: false,
      time: [n * 60_000, (n + 1) * 60_000], values: {}, colors: {}, barIndexOffset: 2,
      drawingChanges: { lines: { set: [addedLine], drop: [] } },
    });
    expect(drawData.drawings?.lines.map(l => l.id)).toEqual([1, 2]);
    expect(drawData.barIndexOffset).toBe(2);

    feed.takeIndicator({
      type: "indicator", instanceId: "draw2", op: "replace", replay: false, meta: [],
      time: [...feed.bars.time], values: {}, colors: {}, barIndexOffset: 7,
      drawings: { lines: [addedLine], labels: [], boxes: [], polylines: [], linefills: [], tables: [] },
    });
    expect(feed.indicators.get("draw2")!.barIndexOffset).toBe(7);
  });

  it("separates forming bar from closed appends so 1m ticks never throw out-of-order", () => {
    const feed = new ChartFeed();
    const events: { kind: string; replace?: boolean }[] = [];
    feed.listen(event => events.push({ kind: event.kind, replace: "replace" in event ? event.replace : undefined }));
    const t0 = 1_700_000_000_000;
    const t1 = t0 + 60_000;
    const t2 = t0 + 120_000;

    feed.takeBars({
      type: "bars", op: "replace", replay: false,
      time: [t0], closeTime: [t1], open: [100], high: [101], low: [99], close: [100.5], volume: [10],
      priceFormat: { precision: 2, minMove: 0.01 },
    });
    feed.takeUpdate({
      type: "update", replay: false,
      bar: { time: t2, closeTime: t2 + 60_000, open: 102, high: 103, low: 101, close: 102.5, volume: 3 },
    });
    expect(feed.bars.time).toEqual([t0, t2]);

    feed.takeBars({
      type: "bars", op: "append", replay: false,
      time: [t1], closeTime: [t2], open: [100.5], high: [102], low: [100], close: [102], volume: [12],
    });
    expect(feed.bars.time).toEqual([t0, t1, t2]);
    expect(feed.bars.close).toEqual([100.5, 102, 102.5]);
    expect(events.at(-1)).toEqual({ kind: "bars", replace: true });

    feed.takeUpdate({
      type: "update", replay: false,
      bar: { time: t1, closeTime: t2, open: 100.5, high: 102, low: 100, close: 999, volume: 12 },
    });
    expect(feed.bars.close[1]).toBe(102);
  });

  it("clears stale ghost drawings on replace without drawings, clears meta on reset, and aligns N closed bars onto N+1 with forming bar", () => {
    const feed = new ChartFeed();
    feed.takeIndicator({
      type: "indicator", instanceId: "ind1", op: "replace", replay: false,
      meta: [], time: [1000], values: {}, colors: {},
      drawings: { lines: [], labels: [], boxes: [], tables: [], polylines: [], linefills: [] },
    });
    expect(feed.indicators.get("ind1")?.drawings).not.toBeNull();
    feed.takeIndicator({
      type: "indicator", instanceId: "ind1", op: "replace", replay: false,
      meta: [], time: [1000], values: {}, colors: {},
    });
    expect(feed.indicators.get("ind1")?.drawings).toBeNull();

    feed.takeBars(bars([1000]));
    feed.takeIndicator({
      type: "indicator", instanceId: "rsi", op: "replace", replay: false,
      meta: [{ id: "h1", kind: "hline", price: 70 }], time: [1000], values: { rsi: [50] }, colors: {},
    });
    feed.reset(2);
    expect(feed.indicators.get("rsi")!.meta).toEqual([]);
    expect(feed.indicators.get("rsi")!.values).toEqual({});

    feed.takeBars({
      type: "bars", op: "replace", time: [1000, 2000], closeTime: [2000, 3000],
      open: [10, 11], high: [12, 13], low: [9, 10], close: [11, 12], volume: [100, 200],
      hasMoreBefore: false, limitReached: false, boxSize: null,
    });
    feed.takeUpdate({
      type: "update",
      bar: { time: 3000, closeTime: 4000, open: 12, high: 14, low: 11, close: 13, volume: 75 },
    });
    feed.takeIndicator({
      type: "indicator", instanceId: "volume", op: "replace",
      meta: [{ id: "volume", kind: "plot", title: "Vol", style: "columns" }],
      behindChart: false, noScale: true, time: [1000, 2000],
      values: { volume: [100, 200] }, colors: { volume: ["#26a69a", "#26a69a"] },
    });
    expect(feed.indicators.get("volume")?.values.volume).toEqual([100, 200, null]);
  });

  it("replay append past 50,000 bars allocates fresh sliced bars and marks replayStep=true", () => {
    const feed = new ChartFeed();
    const events: Array<{ kind: string; replace?: boolean; replay?: boolean; replayStep?: boolean }> = [];
    feed.listen(ev => {
      if (ev.kind === "bars") events.push(ev);
    });
    const n = 50_000;
    const arr = Array.from({ length: n }, (_, i) => i * 60_000);
    feed.takeBars({
      type: "bars", op: "replace", replay: true,
      time: [...arr], closeTime: [...arr], open: [...arr], high: [...arr], low: [...arr], close: [...arr], volume: [...arr],
    });
    const beforeBars = feed.bars;
    const beforeTime0 = beforeBars.time[0];

    feed.takeBars({
      type: "bars", op: "append", replay: true,
      time: [n * 60_000], closeTime: [(n + 1) * 60_000], open: [1], high: [2], low: [0.5], close: [1.5], volume: [10],
    });

    // Previous bars snapshot remains unmutated so ChartView.setBars keptWindow() compares pre-trim times accurately.
    expect(feed.bars).not.toBe(beforeBars);
    expect(beforeBars.time[0]).toBe(beforeTime0);
    expect(feed.bars.time.length).toBe(50_000);
    expect(feed.bars.time[0]).toBe(60_000);
    expect(feed.bars.time.at(-1)).toBe(n * 60_000);
    expect(events.at(-1)).toEqual({ kind: "bars", replace: true, replay: true, replayStep: true });
  });
});
