import { expect, it } from "vitest";
import { alignedMarkers, alignedPoints, layerPanes, lookupResearchValue, matchesLayer, tradeGlyphs } from "./researchLayer";

const day = (d: number, hour = "13:30") => `2025-06-0${d}T${hour}:00Z`;
const open = (d: number) => Date.parse(day(d, "04:00")); // Market's US daily bar opens at local midnight.
it("aligns fills to actual bar opens, including every fill within a coarser candle", () => {
  const markers = [
    { time: day(2), side: "buy" as const, price: 104.25, quantity: 3 },
    { time: day(3, "15:00"), side: "sell" as const, price: 107, quantity: 2 },
  ];
  expect(alignedMarkers([open(2), open(3)], markers, open(2), open(4)).map(row => row.open)).toEqual([open(2), open(3)]);
  expect(alignedMarkers([open(2)], markers, open(2), open(4)).map(row => [row.open, row.marker.price]))
    .toEqual([[open(2), 104.25], [open(2), 107]]);
});

const colors = { up: "#0c9", down: "#e34" };
const buy = { time: open(2), index: 0, side: "buy" as const };
const sell = { time: open(3), index: 1, side: "sell" as const };
it("defaults to enlarged Buy and Sell arrows on the correct side using the chart colors", () => {
  expect(tradeGlyphs([buy, sell], colors, undefined, 10)).toEqual([
    { time: buy.time, position: "belowBar", shape: "arrowUp", color: colors.up, size: 1.6, text: "Buy" },
    { time: sell.time, position: "aboveBar", shape: "arrowDown", color: colors.down, size: 1.6, text: "Sell" },
  ]);
});
it("respects localized, hidden and resized trade labels without shifting the markers", () => {
  const zh = tradeGlyphs([buy, sell], colors, { labels: "zh", size: 2 }, 1);
  expect(zh.map(m => [m.text, m.size])).toEqual([["买入", 2], ["卖出", 2]]);
  const arrows = tradeGlyphs([buy, sell], colors, { labels: "off", size: 1 }, 1);
  expect(arrows.map(m => [m.time, m.text, m.size])).toEqual([[buy.time, undefined, 1], [sell.time, undefined, 1]]);
});
it("combines same-side fills per candle while preserving opposite sides and restores labels on zoom", () => {
  const points = [buy, buy, { ...buy, side: sell.side }, { ...sell, side: buy.side }, sell];
  const sparse = tradeGlyphs(points, colors, undefined, 5);
  expect(sparse.map(m => m.text)).toEqual(["Buy", "Sell", undefined, undefined]);
  expect(tradeGlyphs(points, colors, undefined, 1).map(m => m.text)).toEqual(["Buy", "Sell", "Buy", "Sell"]);
  expect(points).toHaveLength(5);
  expect(tradeGlyphs([], colors, undefined, 1)).toEqual([]);
});

it("uses the last available value in each coarse candle, including a null, without moving the daily close to tomorrow", () => {
  const points = [{ time: day(2, "20:00"), value: 42 }, { time: day(2, "18:00"), value: 40 },
    { time: day(3, "20:00"), value: null }];
  expect(alignedPoints([open(2), open(3)], points, open(2), open(4))).toEqual([{ time: open(2), value: 42 }, { time: open(3) }]);
  expect(alignedPoints([open(2)], points, open(2), open(4))).toEqual([{ time: open(2) }]);
});

it("shows a layer only with its instrument and adjustment and lays equity above price", () => {
  const layer = { instrumentId: "SPY", adjustment: "split" as const };
  expect(matchesLayer(layer, "SPY", "split")).toBe(true);
  expect(matchesLayer(layer, "AAPL", "split")).toBe(false);
  expect(matchesLayer(layer, "SPY", "raw")).toBe(false);
  const panes = layerPanes([{ id: "price", height: 3, collapsed: false }], [{ id: "r1", panes: [
    { key: "equity", title: "Equity", position: "above" }, { key: "rank", title: "Rank", position: "below" }] }]);
  expect(panes.map(pane => pane.id)).toEqual(['["r1","equity"]', "price", '["r1","rank"]']);
});

it("preserves intraday fills inside the final daily bar and falls back to latest valid research point", () => {
  const day1 = Date.parse("2025-06-02T00:00:00Z");
  const day2 = Date.parse("2025-06-03T00:00:00Z");
  const day3 = Date.parse("2025-06-04T00:00:00Z");
  const times = [day1, day2, day3];
  const closeTimes = [day2, day3, day3 + 86_400_000];
  const markers = [
    { time: "2025-06-03T15:30:00Z", side: "buy" as const, price: 105, quantity: 2 },
    { time: "2025-06-04T09:30:00Z", side: "sell" as const, price: 110, quantity: 2 },
  ];
  const aligned = alignedMarkers(times, markers, day1, day2, closeTimes);
  expect(aligned).toHaveLength(1);
  expect(aligned[0].open).toBe(day2);
  expect(aligned[0].marker.price).toBe(105);

  const entries = [
    { time: 1000, value: 10.5 },
    { time: 2000, value: 12.25 },
  ];
  expect(lookupResearchValue(entries, 3000, true)).toBe(12.25);
  expect(lookupResearchValue(entries, 1500, false)).toBe(10.5);
  expect(lookupResearchValue(entries, undefined, true)).toBe(12.25);
});
