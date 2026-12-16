import { expect, it } from "vitest";
import { BackTargets } from "./panelBack";

it("handles only the active panel, falls through empty layers and unregisters on unmount", () => {
  const targets = new BackTargets(), calls: string[] = [];
  const add = (panel: string, layer: Parameters<BackTargets["add"]>[1], yes = true) =>
    targets.add(panel, layer, () => { calls.push(panel + layer); return yes; });
  const remove = add("a", "detail");
  add("a", "page");
  add("a", "overlay", false);
  add("b", "overlay");
  expect(targets.back("a")).toBe(true);
  expect(calls).toEqual(["aoverlay", "adetail"]);
  remove();
  expect(targets.back("a")).toBe(true);
  expect(calls.slice(-2)).toEqual(["aoverlay", "apage"]);
  expect(targets.back("closed")).toBe(false);
});
it("a detail that dismisses itself cannot also close its parent", () => {
  const targets = new BackTargets();
  let dismissed = false;
  const remove = targets.add("a","detail", () => { remove(); return true; });
  targets.add("a","section", () => { dismissed = true; return true; });
  targets.back("a");
  expect(dismissed).toBe(false);
  targets.back("a");
  expect(dismissed).toBe(true);
});
