import { describe, expect, it } from "vitest";
import { formatSweepCellSummary } from "../objects";
import { EXTRACT_KINDS } from "./ExtractSheet";
import { madeWhen } from "./RunBand";

describe("Notebook run band and extract targets", () => {
  it("formats run creation timestamp in UTC", () => {
    const made = new Date(Date.UTC(2026, 10, 8, 5, 12));
    expect(madeWhen(made)).toBe("Nov 8, 05:12 UTC");
  });

  it("exposes only unified formal research targets (signal, allocation, strategy)", () => {
    expect([...EXTRACT_KINDS]).toEqual(["signal", "allocation", "strategy"]);
  });

  it("formats human-readable sweep cell combinations for strategy and allocation runs", () => {
    expect(formatSweepCellSummary({
      sweepSummary: { axes: [{ name: "fast", label: "Fast" }] },
      cellSummary: { cell: 2, "param.fast": 12, sharpe: 1.4 },
    })).toBe("Fast 12");
    expect(formatSweepCellSummary({
      cellSummary: { cell: 1, row: 0, col: 1, state: "completed", lookback: 126, max_weight: 40, sharpe: 1.1 },
    })).toBe("Lookback 126d · Max weight 40%");
  });
});
