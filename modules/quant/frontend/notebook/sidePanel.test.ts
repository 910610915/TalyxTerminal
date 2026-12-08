import { describe, expect, it } from "vitest";
import { libraryEntries, readLine, sizeText, visibleRows } from "./SidePanel";

describe("The notebook side panel helpers", () => {
  it("formats library read snippets with version for versioned items and without for one-off items", () => {
    expect(readLine({ group: "Factors", name: "Reversal 1M", variable: "reversal_1m", version: 2, tone: "ok", note: "v2" }))
      .toBe('reversal_1m = q.library.read("Reversal 1M", version=2)');
    expect(readLine({ group: "One-off data", name: "Earnings windows", variable: "earnings_windows", version: null, tone: "muted", note: "one-off" }))
      .toBe('earnings_windows = q.library.read("Earnings windows")');
  });

  it("groups library items by kind and reads their newest live version", () => {
    const items = libraryEntries({
      items: [
        { name: "A", kind: "factor", state: "ok", versions: [{ version: 1, state: "stopped" }, { version: 2 }, { version: 3, state: "stopped" }] },
        { name: "B", kind: "model", state: "fail", versions: [{ version: 1 }] },
        { name: "C", kind: "data", state: "one_off", versions: [{ version: 1 }] },
      ],
    });
    expect(items.map(item => [item.group, item.version, item.tone])).toEqual([
      ["Factors", 2, "ok"],
      ["Models", 1, "fix"],
      ["One-off data", null, "muted"],
    ]);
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
