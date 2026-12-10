import { describe, expect, it } from "vitest";
import type { SerializedDockview } from "dockview-react";
import { groupRects, layoutSummary, panelRects, planResize } from "./dockLayout";

/* The summary saved with each workspace: every panel's module and its place as
   shares of the workspace, read from the arrangement as saved. */

type Node = { type: "leaf"; data: { id: string; views: string[]; activeView: string }; size: number } | { type: "branch"; data: Node[]; size: number };
const leaf = (id: string, views: string[], size: number, activeView = views[0]): Node => ({ type: "leaf", data: { id, views, activeView }, size });
const layout = (root: Node[], width: number, height: number, orientation = "HORIZONTAL") => ({
  grid: { root: { type: "branch", data: root, size: orientation === "HORIZONTAL" ? height : width }, width, height, orientation },
  panels: {},
} as unknown as SerializedDockview);
const modules: Record<string, string> = { a: "chart", b: "agent", c: "trade", d: "market" };
const moduleOf = (id: string) => modules[id];

describe("layout summary", () => {
  it("a single panel fills the workspace", () => {
    expect(layoutSummary(layout([leaf("g", ["a"], 1600)], 1600, 900), moduleOf)).toEqual({ tiles: [{ module: "chart", x: 0, y: 0, w: 1, h: 1 }] });
  });

  it("three columns keep their widths as shares", () => {
    expect(layoutSummary(layout([leaf("g1", ["a"], 300), leaf("g2", ["b"], 500), leaf("g3", ["c"], 200)], 1000, 700), moduleOf)).toEqual({ tiles: [
      { module: "chart", x: 0, y: 0, w: 0.3, h: 1 },
      { module: "agent", x: 0.3, y: 0, w: 0.5, h: 1 },
      { module: "trade", x: 0.8, y: 0, w: 0.2, h: 1 },
    ] });
  });

  it("a nested split, a stack of tabs (the front one last), at a size other than the window's", () => {
    const nested = layout([
      leaf("g1", ["a"], 400),
      { type: "branch", size: 600, data: [leaf("g2", ["b"], 300), leaf("g3", ["c", "d"], 600, "c")] },
    ], 1000, 900);
    expect(layoutSummary(nested, moduleOf)).toEqual({ tiles: [
      { module: "chart", x: 0, y: 0, w: 0.4, h: 1 },
      { module: "agent", x: 0.4, y: 0, w: 0.6, h: 0.3333 },
      { module: "market", x: 0.4, y: 0.3333, w: 0.6, h: 0.6667 },
      { module: "trade", x: 0.4, y: 0.3333, w: 0.6, h: 0.6667 },
    ] });
  });

  it("a vertical root and at most 64 tiles", () => {
    const tall = layout([leaf("g1", ["a"], 250), leaf("g2", ["b"], 750)], 1200, 1000, "VERTICAL");
    expect(layoutSummary(tall, moduleOf).tiles).toEqual([
      { module: "chart", x: 0, y: 0, w: 1, h: 0.25 },
      { module: "agent", x: 0, y: 0.25, w: 1, h: 0.75 },
    ]);
    const many = layout(Array.from({ length: 70 }, (_, index) => leaf(`g${index}`, ["a"], 10)), 700, 100);
    expect(layoutSummary(many, moduleOf).tiles).toHaveLength(64);
  });
});

describe("panelRects and planResize", () => {
  it("reports each panel's groupId and normalized 0-1 rect including stacked tabs", () => {
    const nested = layout([
      leaf("g1", ["a"], 400),
      { type: "branch", size: 600, data: [leaf("g2", ["b"], 300), leaf("g3", ["c", "d"], 600, "c")] },
    ], 1000, 900);
    const map = panelRects(nested);
    expect(map.get("a")).toEqual({ groupId: "g1", rect: { x: 0, y: 0, w: 0.4, h: 1 } });
    expect(map.get("b")).toEqual({ groupId: "g2", rect: { x: 0.4, y: 0, w: 0.6, h: 0.3333 } });
    expect(map.get("c")).toEqual({ groupId: "g3", rect: { x: 0.4, y: 0.3333, w: 0.6, h: 0.6667 } });
    expect(map.get("d")).toEqual({ groupId: "g3", rect: { x: 0.4, y: 0.3333, w: 0.6, h: 0.6667 } });
  });

  it("resizes a column split proportionally and redistributes siblings", () => {
    const three = layout([leaf("g1", ["a"], 200), leaf("g2", ["b"], 400), leaf("g3", ["c"], 400)], 1000, 800);
    const resized = planResize(three, "g1", 0.5, 1000, 800)!;
    const rects = groupRects(resized, 1, 1);
    expect(rects.get("g1")!.width).toBeCloseTo(0.5, 2);
    expect(rects.get("g2")!.width).toBeCloseTo(0.25, 2);
    expect(rects.get("g3")!.width).toBeCloseTo(0.25, 2);
  });

  it("respects axis hint in nested splits and returns null for a single-group dock", () => {
    const nested = layout([
      leaf("g1", ["a"], 400),
      { type: "branch", size: 600, data: [leaf("g2", ["b"], 300), leaf("g3", ["c"], 700)] },
    ], 1000, 1000);
    const vertical = planResize(nested, "g2", 0.6, 1000, 1000, "top")!;
    expect(groupRects(vertical, 1, 1).get("g2")!.height).toBeCloseTo(0.6, 2);
    expect(groupRects(vertical, 1, 1).get("g1")!.width).toBeCloseTo(0.4, 2);

    const horizontal = planResize(nested, "g2", 0.7, 1000, 1000, "right")!;
    expect(groupRects(horizontal, 1, 1).get("g2")!.width).toBeCloseTo(0.7, 2);
    expect(groupRects(horizontal, 1, 1).get("g1")!.width).toBeCloseTo(0.3, 2);

    const single = layout([leaf("g1", ["a"], 1000)], 1000, 800);
    expect(planResize(single, "g1", 0.5, 1000, 800)).toBeNull();
  });
});
