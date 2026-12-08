import { describe, expect, it } from "vitest";
import { pressBelongsToBar } from "./titleBarPress";

const bar = (children: unknown[]) => ({
  contains: (node: Node | null) => children.includes(node),
});

describe("pressBelongsToBar", () => {
  it("accepts a press on the bar or a descendant inside it", () => {
    const logo = { tag: "logo" }, spacer = { tag: "spacer" };
    expect(pressBelongsToBar(bar([logo, spacer]), logo)).toBe(true);
    expect(pressBelongsToBar(bar([logo, spacer]), spacer)).toBe(true);
  });

  it("rejects a press from a dialog portalled out of the bar", () => {
    expect(pressBelongsToBar(bar([]), { tag: "settings-dialog-title" })).toBe(false);
  });

  it("rejects a missing target", () => {
    expect(pressBelongsToBar(bar([]), null)).toBe(false);
    expect(pressBelongsToBar(bar([]), undefined)).toBe(false);
  });
});
