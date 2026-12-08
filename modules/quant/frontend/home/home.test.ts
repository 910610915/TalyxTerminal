import { describe, expect, it } from "vitest";
import { whenText } from "./cells";
import { columnsFor, sortRows } from "./ObjectsPage";
import { elapsedText } from "./QuantHome";

const T = Date.UTC(2026, 10, 3);
const object = (over = {}) => ({
  id: "o1", kind: "factor", name: "Short-term reversal", folder: null, workspaceId: "ws", inThisWorkspace: true,
  changedAt: T, updatedAt: T, runsCount: 4,
  representative: { run: "r3", number: 3, how: "published", version: "v2" },
  keyNumbers: { rank_ic: 0.0312, t: 3.4, long_short_net: 0.081, turnover: 0.42, horizon: "5D" },
  checks: { passed: 7, total: 9 }, library: { versions: [], text: "v2" }, lastRun: null, workspace: "ws", ...over,
});

describe("Quant home and object table helpers", () => {
  it("formats UTC timestamps and elapsed durations", () => {
    expect(whenText(Date.UTC(2026, 10, 4, 23, 30), Date.UTC(2026, 10, 4, 23, 50))).toBe("today 23:30 UTC");
    const now = Date.UTC(2026, 10, 8, 12);
    expect(elapsedText(now - (12 * 60 + 40) * 1000, now)).toBe("12:40");
    expect(elapsedText(now - 3725 * 1000, now)).toBe("1:02:05");
  });

  it("declares model columns and sorts rows with empty values last", () => {
    expect(columnsFor("model").map(column => column.label)).toEqual(["Test Rank IC", "ICIR", "Long–short, net"]);
    const rows = [
      object({ id: "a", name: "A", keyNumbers: { rank_ic: 0.01 } }),
      object({ id: "b", name: "B", keyNumbers: { rank_ic: 0.03 } }),
      object({ id: "c", name: "C", keyNumbers: null }),
    ];
    expect(sortRows("factor", rows as never, { label: "Rank IC", dir: -1 }).map(row => row.id)).toEqual(["b", "a", "c"]);
    expect(sortRows("factor", rows as never, { label: "Name", dir: 1 }).map(row => row.id)).toEqual(["a", "b", "c"]);
  });
});
