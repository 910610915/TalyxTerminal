import { describe, expect, it } from "vitest";
import { libraryEntries, readLine, sizeText, visibleRows } from "./SidePanel";

describe("The notebook side panel helpers", () => {
  it("formats passive snapshot read snippets with version and without legacy Models group", () => {
    expect(readLine({ group: "Signals", name: "Reversal 1M", variable: "reversal_1m", version: 2, versionId: "fixed2", note: "v2" }))
      .toBe('reversal_1m = q.library.read(version_id="fixed2")');
    expect(readLine({ group: "Strategy returns", name: "Momentum Daily", variable: "momentum_daily", version: 1, versionId: "fixed1", note: "v1" }))
      .toBe('momentum_daily = q.library.read(version_id="fixed1")');
  });

  it("groups passive library snapshots into Signals, Strategy returns, and Allocations (zero Models group)", () => {
    const items = libraryEntries({
      items: [
        { name: "Reversal 1M", kind: "signal", latestVersion: 3, latestVersionId: "fixed3" },
        { name: "MA Cross", kind: "strategy_returns", latestVersion: 2, latestVersionId: "fixed2" },
        { name: "Core Risk Parity", kind: "allocation", latestVersion: 1, latestVersionId: "fixed1" },
      ],
    });
    expect(items).toEqual([
      { group: "Signals", name: "Reversal 1M", variable: "reversal_1m", version: 3, versionId: "fixed3", note: "v3" },
      { group: "Strategy returns", name: "MA Cross", variable: "ma_cross", version: 2, versionId: "fixed2", note: "v2" },
      { group: "Allocations", name: "Core Risk Parity", variable: "core_risk_parity", version: 1, versionId: "fixed1", note: "v1" },
    ]);
    expect(items.some(item => (item.group as string) === "Models")).toBe(false);
  });

  it("formats variable byte sizes and computes virtualized visible row ranges", () => {
    expect([sizeText(null), sizeText(900), sizeText(9 * 1024), sizeText(41 * 1024 ** 2), sizeText(1.4 * 1024 ** 2)])
      .toEqual(["—", "900 B", "9 KB", "41 MB", "1.4 MB"]);

    expect(visibleRows(50, 0)).toEqual({ from: 0, to: 50 });
    const top = visibleRows(1000, 0), middle = visibleRows(1000, 28 * 500);
    expect(top.from).toBe(0);
    expect(top.to - top.from).toBeLessThan(60);
    expect(middle.from).toBe(488);
    expect(middle.to).toBeGreaterThan(500);
    expect(middle.to - middle.from).toBeLessThan(60);
    expect(visibleRows(1000, 28 * 990).to).toBe(1000);
  });
});
