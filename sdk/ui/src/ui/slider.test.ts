import { describe, expect, it } from "vitest";
import { formatSliderValue, stepDecimals } from "./components";

describe("TxSlider numeric formatting", () => {
  it("computes decimal places from both decimal and scientific-notation steps", () => {
    expect(stepDecimals(1)).toBe(0);
    expect(stepDecimals(5)).toBe(0);
    expect(stepDecimals(0.1)).toBe(1);
    expect(stepDecimals(0.25)).toBe(2);
    expect(stepDecimals(0.001)).toBe(3);
    expect(stepDecimals(0.005)).toBe(3);
    expect(stepDecimals(1e-4)).toBe(4);
    expect(stepDecimals(2.5e-4)).toBe(5);
    expect(stepDecimals(0)).toBe(0);
    expect(stepDecimals(-0.1)).toBe(0);
    expect(stepDecimals(Number.NaN)).toBe(0);
  });

  it("formats values to fixed step precision without float noise or width jitter", () => {
    expect(formatSliderValue(100, 1)).toBe("100");
    expect(formatSliderValue(1.0, 0.1)).toBe("1.0");
    expect(formatSliderValue(0.1 + 0.2, 0.1)).toBe("0.3");
    expect(formatSliderValue(0.5, 0.25)).toBe("0.50");
    expect(formatSliderValue(0.005, 0.001)).toBe("0.005");
    expect(formatSliderValue(0.0005, 1e-4)).toBe("0.0005");
    expect(formatSliderValue(-0.0001, 0.01)).toBe("0.00");
    expect(formatSliderValue(-0, 1)).toBe("0");
    expect(formatSliderValue(1e308, 0.01)).not.toBe("Infinity");
    expect(formatSliderValue(Number.NaN, 1)).toBe("");
  });
});
