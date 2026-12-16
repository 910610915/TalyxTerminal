import { expect, it } from "vitest";
import { PanelTrail } from "./workspaceBack";

it("skips closed panels, ignores repeat focus, and doesn't bounce after Back", () => {
  const trail = new PanelTrail(), open = new Set(["agent", "quant", "chart", "market"]);
  for (const id of ["agent","quant","chart","chart","market"]) trail.visit(id,open);
  open.delete("chart");
  trail.visit("market", open);
  expect(trail.back()).toBe("quant");
  trail.visit("quant",open);
  expect(trail.back()).toBe("agent");
  trail.visit("agent",open);
  expect(trail.back()).toBeNull();
});
