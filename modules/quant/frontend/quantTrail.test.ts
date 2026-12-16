import { describe, expect, it } from "vitest";
import { QuantTrail } from "./quantTrail";

describe("quant page navigation", () => {
  const results = {objectId: "a", view: "results" as const, section: "orders", runId: "r", runCell: 3};
  const work = {...results, tab: "log", view: "work" as const};
  it("returns to the same run without undoing pane sizes or collecting scroll history", () => {
    const trail = new QuantTrail();
    trail.visit({objects:true}, results);
    trail.visit({...results, section:"summary"}, results);
    trail.visit(results, work);
    expect(trail.pop({...work, setupWidth: 330})).toMatchObject({...results, setupWidth:330});
    expect(trail.pop(results)).toEqual({objects:true});
    expect(trail.previous(work)).toBeUndefined();
  });
  it("recovers an orders drilldown from a saved panel and does not revisit deleted projects", () => {
    const trail = new QuantTrail();
    expect(trail.pop(work)).toMatchObject(results);
    trail.visit(results, {library:true});
    trail.forget("a");
    expect(trail.previous({library:true})).toBeUndefined();
  });
  it("keeps history separate per split", () => {
    const left = new QuantTrail(), right = new QuantTrail();
    left.visit({library:true, itemId:"test"}, results);
    right.visit({objects:true}, work);
    expect(left.pop(results)).toEqual({library:true, itemId:"test"});
    expect(right.pop(work)).toEqual({objects:true});
  });
});
