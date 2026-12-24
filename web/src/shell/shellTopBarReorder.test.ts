import { describe, expect, it } from "vitest";
import { isOwnWheelTarget, reorderWorkspaceTabIds } from "./ShellTopBar";

describe("reorderWorkspaceTabIds", () => {
  it("moves a dragged tab right or left past sibling midpoints without oscillation on unequal widths", () => {
    // Siblings B [60..260] (mid 160) and C [260..360] (mid 310), dragging A
    expect(reorderWorkspaceTabIds("a", ["b", "c"], [160, 310], 100)).toEqual(["a", "b", "c"]);
    expect(reorderWorkspaceTabIds("a", ["b", "c"], [160, 310], 165)).toEqual(["b", "a", "c"]);
    expect(reorderWorkspaceTabIds("a", ["b", "c"], [160, 310], 320)).toEqual(["b", "c", "a"]);

    // After A moves past B, B shifts left to [0..200] (mid 100) while C stays at [260..360] (mid 310).
    // At the same pointer X=165, A stays stably between B and C (no ping-pong).
    expect(reorderWorkspaceTabIds("a", ["b", "c"], [100, 310], 165)).toEqual(["b", "a", "c"]);

    // Dragging C left past B (mid 160) and A (mid 30)
    expect(reorderWorkspaceTabIds("c", ["a", "b"], [30, 160], 150)).toEqual(["a", "c", "b"]);
    expect(reorderWorkspaceTabIds("c", ["a", "b"], [30, 160], 20)).toEqual(["c", "a", "b"]);
  });

  it("swaps a wide left tab past a narrow right tab using pointer X", () => {
    // Wide tab "Chart workspace" [0..145] on left, narrow "Untitled" [145..210] (mid 177.5) on right.
    // Even if visual dx is clamped to 65px, pointer X reaches 180 (> 177.5) and swaps cleanly.
    expect(reorderWorkspaceTabIds("chart", ["untitled"], [177.5], 170)).toEqual(["chart", "untitled"]);
    expect(reorderWorkspaceTabIds("chart", ["untitled"], [177.5], 180)).toEqual(["untitled", "chart"]);
    // After swap, "Untitled" moves to [0..65] (mid 32.5); keeping pointer at 180 stays stable.
    expect(reorderWorkspaceTabIds("chart", ["untitled"], [32.5], 180)).toEqual(["untitled", "chart"]);
  });
});

describe("isOwnWheelTarget", () => {
  it("accepts wheel targets inside the strip and ignores portal targets outside it", () => {
    class FakeNode {
      constructor(private readonly descendants: Set<FakeNode> = new Set()) {}
      contains(other: unknown): boolean {
        return other === this || this.descendants.has(other as FakeNode);
      }
    }
    const prevNode = globalThis.Node;
    (globalThis as unknown as { Node: unknown }).Node = FakeNode;
    try {
      const childTab = new FakeNode();
      const portalItem = new FakeNode();
      const strip = new FakeNode(new Set([childTab]));
      expect(isOwnWheelTarget({ currentTarget: strip, target: childTab })).toBe(true);
      expect(isOwnWheelTarget({ currentTarget: strip, target: strip })).toBe(true);
      expect(isOwnWheelTarget({ currentTarget: strip, target: portalItem })).toBe(false);
      expect(isOwnWheelTarget({ currentTarget: strip, target: null })).toBe(false);
    } finally {
      (globalThis as unknown as { Node: unknown }).Node = prevNode;
    }
  });
});
