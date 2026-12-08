import { describe, expect, it } from "vitest";
import { ChartBinding, crosshairPriceKey, type CrosshairSync } from "../chart/binding";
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

  it("crosshairPriceKey matches same instrument across timeframes and separates differing symbols, priceBasis, or adjustment", () => {
    const base = {
      instrument: { instrumentId: "vi2_xau" } as never,
      series: {
        identityVersion: 1 as const, seriesId: "s1", instrumentId: "vi2_xau", capability: "ohlcv" as const,
        timeframe: "1m", priceBasis: "last" as const, sessionScope: "continuous" as const,
        adjustment: "raw" as const, adjustmentAnchor: null, importId: null,
      },
    };
    const otherTf = { ...base, series: { ...base.series, seriesId: "s2", timeframe: "15m" } };
    const otherSymbol = { ...base, instrument: { instrumentId: "vi2_btc" } as never };
    const markBasis = { ...base, series: { ...base.series, priceBasis: "mark" as const } };
    const splitAdj = { ...base, series: { ...base.series, adjustment: "split" as const } };

    expect(crosshairPriceKey(base)).toBe(crosshairPriceKey(otherTf));
    expect(crosshairPriceKey(base)).not.toBe(crosshairPriceKey(otherSymbol));
    expect(crosshairPriceKey(base)).not.toBe(crosshairPriceKey(markBasis));
    expect(crosshairPriceKey(base)).not.toBe(crosshairPriceKey(splitAdj));
  });

  it("ChartBinding.syncCrosshair protects non-synced crosshairs from stale clears and clears siblings on teardown", () => {
    const calls: [number | null, unknown][] = [];
    const emitted: (CrosshairSync | null)[] = [];
    const doc = {
      instrument: { instrumentId: "vi2_xau" },
      series: {
        identityVersion: 1, seriesId: "s1", instrumentId: "vi2_xau", capability: "ohlcv",
        timeframe: "5m", priceBasis: "last", sessionScope: "continuous",
        adjustment: "raw", adjustmentAnchor: null, importId: null,
      },
    };
    const fake = {
      chartId: "c1",
      document: doc,
      view: {
        showCrosshairAt: (time: number | null, opts?: unknown) => calls.push([time, opts]),
        dispose: () => undefined,
      },
      syncedCrosshair: false,
      pointerCrosshairActive: false,
      awayFromLatest: false,
      events: { crosshair: (sync: CrosshairSync | null) => emitted.push(sync) },
      research: { clearRendered: () => undefined },
      eventMarks: { detach: () => undefined },
      series: { disposeAll: () => undefined },
      orderFlow: null,
      stopViewAlertLayout: null,
      controller: null,
    };

    // Clearing when not synced is a no-op (never wipes an active pointer crosshair on cross-pane transition).
    ChartBinding.prototype.syncCrosshair.call(fake, null);
    expect(calls).toEqual([]);

    // Syncing same priceKey forwards exact price; subsequent null clear resets it once.
    const key = crosshairPriceKey(doc as never);
    ChartBinding.prototype.syncCrosshair.call(fake, { time: 2000, price: 105.5, priceKey: key });
    expect(calls).toEqual([[2000, { price: 105.5, hideHorzWithoutPrice: true }]]);
    ChartBinding.prototype.syncCrosshair.call(fake, null);
    ChartBinding.prototype.syncCrosshair.call(fake, null);
    expect(calls).toEqual([
      [2000, { price: 105.5, hideHorzWithoutPrice: true }],
      [null, undefined],
    ]);

    // Tearing down a chart while it owns an active pointer crosshair emits crosshair(null) to clear siblings.
    fake.pointerCrosshairActive = true;
    (ChartBinding.prototype as unknown as { teardown(): void }).teardown.call(fake);
    expect(emitted).toEqual([null]);
    expect(fake.pointerCrosshairActive).toBe(false);
  });
});
