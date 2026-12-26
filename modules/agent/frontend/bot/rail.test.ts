import { describe, expect, it } from "vitest";
import { botModelPatch } from "./Rail";

describe("botModelPatch", () => {
  it("preserves explicit empty thinking string and 'off' when updating bot model choices", () => {
    expect(botModelPatch({ thinking: "off" })).toEqual({ thinking: "off" });
    expect(botModelPatch({ thinking: "" })).toEqual({ thinking: "" });
    expect(botModelPatch({ model: "m2", thinking: "" })).toEqual({ model: "m2", thinking: "" });
    expect(botModelPatch({ model: "m2", thinking: "high" })).toEqual({ model: "m2", thinking: "high" });
    expect(botModelPatch({ model: "m2" })).toEqual({ model: "m2" });
    expect(botModelPatch({})).toEqual({});
  });
});
