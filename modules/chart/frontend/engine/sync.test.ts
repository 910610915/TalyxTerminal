import { describe, expect, it } from "vitest";
import { TimeMap } from "./timeMap";
import { chartStyles } from "../styles";

describe("Chart multi-chart sync & crosshair regression rules", () => {
  it("TimeMap continuous logical-to-time round-trips without integer quantization drift across 1m and 1h", () => {
    const start = Date.parse("2026-06-01T00:00:00Z");
    const m1 = 60_000;
    const h1 = 3_600_000;
    const bars1m = {
      time: Array.from({ length: 180 }, (_, i) => start + i * m1),
      closeTime: Array.from({ length: 180 }, (_, i) => start + (i + 1) * m1),
    };
    const bars1h = {
      time: Array.from({ length: 24 }, (_, i) => start + i * h1),
      closeTime: Array.from({ length: 24 }, (_, i) => start + (i + 1) * h1),
    };
    const map1m = new TimeMap(bars1m, { kind: "continuous", step: m1 });
    const map1h = new TimeMap(bars1h, { kind: "continuous", step: h1 });

    // A narrow 20-minute window on 1m maps continuously into a 0.333-bar slice on 1h without widening to 2 hours.
    const fromTime = map1m.toTime(70.25)!;
    const toTime = map1m.toTime(90.75)!;
    expect(toTime - fromTime).toBeCloseTo(20.5 * m1, 0);

    const h1From = map1h.toLogical(fromTime)!;
    const h1To = map1h.toLogical(toTime)!;
    expect(h1To - h1From).toBeCloseTo(20.5 / 60, 6);

    // Round-trip back from 1h preserves the exact window width.
    expect(map1h.toTime(h1From)).toBeCloseTo(fromTime, 0);
    expect(map1h.toTime(h1To)).toBeCloseTo(toTime, 0);
  });

  it("Chart styles do not swallow pointer events on pure-text OHLC legend children and keep PricePlus on the axis", () => {
    expect(chartStyles).not.toContain(".chart-legend-row > * { pointer-events: auto; }");
    expect(chartStyles).toContain(".chart-legend-row :is(button, a, .chart-legend-actions) { pointer-events: auto; }");
    expect(chartStyles).toContain(".chart-price-plus { position: absolute; z-index: 3; transform: translate(35%, -50%);");
    expect(chartStyles).toContain('.chart-price-plus[data-side="left"] { transform: translate(-35%, -50%); }');
  });
});
