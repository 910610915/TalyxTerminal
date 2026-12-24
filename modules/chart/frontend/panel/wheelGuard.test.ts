import { describe, expect, it } from "vitest";
import type { WheelEvent } from "react";
import { wheelSideways } from "./TopBar";

describe("wheelSideways portal wheel bubble guard", () => {
  it("scrolls the bar horizontally for own descendants and ignores portal targets outside the bar", () => {
    class FakeNode {
      scrollLeft = 100;
      constructor(private readonly descendants: Set<FakeNode> = new Set()) {}
      contains(other: unknown): boolean {
        return other === this || this.descendants.has(other as FakeNode);
      }
    }
    const prevNode = globalThis.Node;
    (globalThis as unknown as { Node: unknown }).Node = FakeNode;
    try {
      const toolbarButton = new FakeNode();
      const portalMenuItem = new FakeNode();
      const bar = new FakeNode(new Set([toolbarButton]));

      // Scrolling inside a Radix Portal menu bubbles in React's tree to the bar: must NOT hijack scrollLeft.
      wheelSideways({
        currentTarget: bar,
        target: portalMenuItem,
        deltaX: 0,
        deltaY: 120,
      } as unknown as WheelEvent<HTMLElement>);
      expect(bar.scrollLeft).toBe(100);

      // Scrolling directly over the toolbar button DOES turn the bar sideways.
      wheelSideways({
        currentTarget: bar,
        target: toolbarButton,
        deltaX: 0,
        deltaY: 45,
      } as unknown as WheelEvent<HTMLElement>);
      expect(bar.scrollLeft).toBe(145);
    } finally {
      (globalThis as unknown as { Node: unknown }).Node = prevNode;
    }
  });
});
