import { describe, expect, it } from "vitest";
import { chapterAt } from "./Report";

describe("Continuous result report", () => {
  it("follows a chapter in both directions, including fractional scroll offsets", () => {
    const tops = [0, 510, 850, 1430];
    expect([0, 509.5, 825, 1431, 820, 456].map(y => chapterAt(tops, y, 1840)))
      .toEqual([0, 1, 1, 3, 1, 0]);
  });

  it("activates a short last chapter at the bottom without skipping the first on a page that fits", () => {
    expect(chapterAt([0, 500, 1100], 830, 830)).toBe(2);
    expect(chapterAt([0, 500, 1100], 824, 830)).toBe(1);
    expect(chapterAt([0, 200], 0, 0)).toBe(0);
  });

  it("tracks content reflow without assuming a fixed chapter height or count", () => {
    const y = 640;
    expect(chapterAt([0, 500, 600], y, 900)).toBe(2);
    expect(chapterAt([0, 500, 850], y, 1150)).toBe(1);
    expect(chapterAt([0, 880], y, 960)).toBe(0);
  });
});
