import { describe, expect, it } from "vitest";
import type { Alert, Condition, Operand } from "../wire";
import { linesFromAlerts, withPrice } from "./alertLines";

const price: Operand = { kind: "price", field: "close" };
const volume: Operand = { kind: "price", field: "volume" };
const value = (amount: number): Operand => ({ kind: "value", value: amount });
const indicator = (output: string): Operand => ({ kind: "indicator", definition: { source: "builtin", id: "rsi" }, params: {}, output });

const target = (instrumentId: string) => ({ kind: "series", instrument: { instrumentId }, series: { timeframe: "1m" } }) as unknown as Alert["target"];
const crossing = (amount: number): Condition => ({ left: price, op: "crossing", right: value(amount) });

const alert = (id: string, conditions: Condition[], overrides: Partial<Alert> = {}): Alert => ({
  id, revision: 3, state: "active", createdAt: 0, fireCount: 0, outdated: false,
  target: target("binance:BTCUSDT"), conditions, frequency: "once", expiresAt: null, message: `alert ${id}`, name: null,
  channels: { toast: true, sound: true, mobile: false }, ...overrides,
});

describe("alertLines", () => {
  it("extracts active price-value alert lines and excludes volume, indicator, drawing, paused, and watchlist alerts", () => {
    const lines = linesFromAlerts([
      alert("a", [crossing(100)]),
      alert("b", [crossing(100)]),
      alert("c", [crossing(110)]),
      alert("vol", [{ left: volume, op: "greater", right: value(500_000) }]),
      alert("paused", [crossing(120)], { state: "paused" }),
      alert("other", [crossing(130)], { target: target("binance:ETHUSDT") }),
      alert("indicator", [{ left: indicator("rsi"), op: "greater", right: value(70) }]),
      alert("drawing", [{ left: { kind: "drawing", chartId: "chart", drawingId: "d1" }, op: "crossing", right: price }]),
      alert("watchlist", [crossing(140)], { target: { kind: "watchlist", watchlistId: "w", timeframe: "1m" } }),
    ], "binance:BTCUSDT");
    expect(lines).toEqual([
      { key: "a:100", alertId: "a", price: 100, draggable: true },
      { key: "c:110", alertId: "c", price: 110, draggable: true },
    ]);
  });

  it("marks multi-value and mixed alerts non-draggable and deduplicates preferring draggable alerts", () => {
    const lines = linesFromAlerts([
      alert("channel", [{ left: price, op: "entering_channel", right: value(90), right2: value(110) }]),
      alert("mixed", [crossing(100), { left: volume, op: "greater", right: value(1000) }]),
      alert("single", [crossing(100)]),
    ], "binance:BTCUSDT");
    expect(lines).toEqual([
      { key: "channel:90", alertId: "channel", price: 90, draggable: false },
      { key: "single:100", alertId: "single", price: 100, draggable: true },
      { key: "channel:110", alertId: "channel", price: 110, draggable: false },
    ]);
  });

  it("moves a single price operand cleanly and rejects volume/indicator/multi-value alerts in withPrice", () => {
    const ok = withPrice(alert("a", [crossing(100)]), 123.5);
    expect(ok?.spec.conditions[0].right).toEqual({ kind: "value", value: 123.5 });
    expect(withPrice(alert("vol", [{ left: volume, op: "greater", right: value(500_000) }]), 100)).toBeNull();
    expect(withPrice(alert("ind", [{ left: indicator("rsi"), op: "greater", right: value(70) }]), 60)).toBeNull();
    expect(withPrice(alert("ch", [{ left: price, op: "entering_channel", right: value(90), right2: value(110) }]), 100)).toBeNull();
  });
});
