import { describe, expect, it } from "vitest";
import { grid, group, leaves, move, reconcile } from "./layout";

describe("intraday sheets", () => {
  it("splits and merges without losing inactive sheets", () => {
    const first = group(["a", "b", "c"]);
    const second = move(first, "b", "a", "right");
    expect(leaves(second).map(g => g.active)).toEqual(["a", "b"]);
    expect(leaves(move(second, "b", "a", "center"))).toEqual([{tabs:["a", "c", "b"], active:"b"}]);
    expect(first.tabs).toEqual(["a", "b", "c"]);
  });
  it("collapses empty panes on removal and puts new stocks in the first pane", () => {
    const before = grid(["a", "b", "c", "d"], 4);
    expect(leaves(reconcile(before, ["b", "d", "e"]))).toEqual([
      {tabs:["b", "e"], active:"b"}, {tabs:["d"], active:"d"},
    ]);
  });
  it("retains 100 tabs while limiting visible charts to eight", () => {
    const symbols = Array.from({length:100}, (_,i) => String(i));
    const tree = grid(symbols, 8);
    expect(move(tree, "12", "1", "right")).toBe(tree);
    expect(leaves(tree).flatMap(g => g.tabs)).toHaveLength(100);
  });
});
