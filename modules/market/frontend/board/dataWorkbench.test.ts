import { describe, expect, it } from "vitest";
import { computeLibraryYearAxis } from "./dataPanelShared";
import { dataTabVisibility, initialVisitedTabs, markVisitedTab } from "./LiveDataPanel";
import { boardStyles } from "./styles";

describe("UI-03, UI-01 & DES-11 Market Data Workbench contracts", () => {
  it("computeLibraryYearAxis prevents year label collisions across narrow and standard column widths", () => {
    const entries = [
      { first: "2018-01-01", last: "2026-12-22" },
      { first: "2020-05-01", last: "2026-12-22" },
    ];
    for (const widthPx of [120, 160, 188, 220, 320]) {
      const axis = computeLibraryYearAxis(entries, 2026, widthPx);
      expect(axis.tickItems.length).toBeGreaterThanOrEqual(1);
      expect(axis.ticks).toEqual(axis.tickItems.map(item => item.year));
      const labelPx = 30;
      let prevRight = -Infinity;
      for (const item of axis.tickItems) {
        const x = (item.pct / 100) * widthPx;
        const left = item.edge === "start" ? x : item.edge === "end" ? x - labelPx : x - labelPx / 2;
        const right = left + labelPx;
        expect(left).toBeGreaterThanOrEqual(prevRight + 10);
        prevRight = right;
      }
    }
  });

  it("removes unscoped [data-talyx-overlays] .tx-menu global CSS leak and keeps .mkb-dp-side/.mkb-dp-acts responsive", () => {
    expect(boardStyles).not.toContain("[data-talyx-overlays] .tx-menu");
    expect(boardStyles).toContain(".mkb .tx-menu");
    expect(boardStyles).toMatch(/\.mkb-dp-side\s*\{[^}]*clamp\(/);
    expect(boardStyles).toMatch(/\.mkb-dp-acts\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(boardStyles).toMatch(/\.mkb-dp-axis span\s*\{[^}]*white-space:\s*nowrap/);
  });

  it("LiveDataPanel tab visibility mounts lazily, preserves visited tabs hidden on switch, and marks only the active tab active", () => {
    const visited0 = initialVisitedTabs("get");
    expect(dataTabVisibility(visited0, "get", "get")).toEqual({ mounted: true, hidden: false, active: true });
    expect(dataTabVisibility(visited0, "get", "library")).toEqual({ mounted: false, hidden: true, active: false });
    expect(dataTabVisibility(visited0, "get", "sources")).toEqual({ mounted: false, hidden: true, active: false });

    // Switching to library mounts library while keeping get mounted+hidden and inactive (pausing polling/Escape).
    const visited1 = markVisitedTab(visited0, "library");
    expect(dataTabVisibility(visited1, "library", "get")).toEqual({ mounted: true, hidden: true, active: false });
    expect(dataTabVisibility(visited1, "library", "library")).toEqual({ mounted: true, hidden: false, active: true });
    expect(dataTabVisibility(visited1, "library", "sources")).toEqual({ mounted: false, hidden: true, active: false });

    // Re-selecting an already-visited tab keeps the same visited set reference and reactivates get.
    const visited2 = markVisitedTab(visited1, "get");
    expect(visited2).toBe(visited1);
    expect(dataTabVisibility(visited2, "get", "get")).toEqual({ mounted: true, hidden: false, active: true });
    expect(dataTabVisibility(visited2, "get", "library")).toEqual({ mounted: true, hidden: true, active: false });
  });
});
