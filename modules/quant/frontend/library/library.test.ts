import { describe, expect, it } from "vitest";
import { valuesQuery } from "./ItemValues";
import { archiveBlock, moreItems, tabsFor } from "./LibraryItem";
import { clampSplit, neighbour } from "./LibraryPage";
import { stateWord, type LibraryRow } from "./LibraryTable";
import { periodUnit } from "./Production";

const DAY = 86_400_000;
const T = Date.UTC(2026, 10, 3);
const row = (over: Partial<LibraryRow> = {}): LibraryRow => ({
  itemId: "i1", name: "Short-term reversal", kind: "factor", createdAt: T, updatedAt: T,
  state: "ok", stateLabel: "On time", stateCount: 0, attention: false,
  versions: [{ versionId: "v1", version: 1, state: "producing", health: "ok", count: 0, auto: true, users: 0, publishedAt: T, stoppedAt: null, archivedAt: null }],
  producing: [1], users: 0, usersList: [], shownVersion: 1, shownVersionId: "v1", freq: "Daily",
  measure: "Rank IC 5D", universe: "S&P 500", auto: true, latestPeriod: T, latestNames: 482,
  last20: Array.from({ length: 20 }, (_, index) => ({ period: T - (19 - index) * DAY, result: "ok", readyAt: null, dueAt: null, why: null })),
  published: 0.0153, after: 0.0031, collecting: false, collectingNeed: 60, settled: 80, pending: 5,
  origin: null, oneOff: false, inputs: [], nextDue: null, ...over,
});

describe("Library pure helpers", () => {
  it("computes state words, tab sets, and period units", () => {
    expect(stateWord(row({ state: "fail", stateLabel: "Failed", stateCount: 2, attention: true }))).toEqual({ tone: "fix", text: "Failed ×2" });
    expect(stateWord(row({ state: "weak", stateLabel: "Weaker" })).tone).toBe("watch");
    expect(stateWord(row({ state: "stopped", stateLabel: "Stopped" })).tone).toBe("muted");

    expect(tabsFor({ kind: "data", oneOff: true, versions: 1 }).map(tab => tab.id)).toEqual(["overview", "values", "versions"]);
    expect(tabsFor({ kind: "factor", oneOff: false, versions: 2 }).map(tab => tab.id)).toEqual(["overview", "values", "log", "versions"]);
    expect(tabsFor({ kind: "allocation", oneOff: false, versions: 1 }).map(tab => tab.label)).toContain("Weights");

    expect(periodUnit("Daily")).toBe("trading days");
    expect(periodUnit("Daily", 1)).toBe("trading day");
    expect(periodUnit("Weekly")).toBe("weeks");
    expect(periodUnit("1h")).toBe("periods");
  });

  it("handles keyboard navigation, split clamping, valuesQuery, archive guards, and menu items", () => {
    const ids = ["a", "b", "c"];
    expect(neighbour(ids, "b", 1)).toBe("c");
    expect(neighbour(ids, "b", -1)).toBe("a");
    expect(neighbour(ids, "c", 1)).toBe("c");
    expect(neighbour(ids, "a", -1)).toBe("a");

    expect(clampSplit(1200, 5000)).toBeLessThanOrEqual(1200 - 520);
    expect(clampSplit(1200, 10)).toBeGreaterThanOrEqual(300);

    expect(valuesQuery({ date: T, order: "top", q: "AA", page: 2 })).toEqual({ date: T, order: "top", q: "AA", page: 2 });

    expect(archiveBlock({ state: "producing", version: 2, users: [] })).toBe("Stop v2 first; a stopped version nobody uses can be archived");
    expect(archiveBlock({ state: "stopped", version: 1, users: [{}] })).toBe("Still in use");
    expect(archiveBlock({ state: "stopped", version: 1, users: [] })).toBe("");
    expect(archiveBlock({ state: "archived", version: 1, users: [] })).toBe("Already archived");

    expect(moreItems({ state: "producing", kind: "factor" }).map(item => item.id)).toEqual(["code", "notebook"]);
    expect(moreItems({ state: "fixed", kind: "data" }).map(item => item.id)).toEqual(["notebook"]);
  });
});
