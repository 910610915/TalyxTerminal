import { describe, expect, it } from "vitest";
import type { Source } from "./data";
import { groupsOf } from "./Sources";

const source = (id: string, enabled: boolean, status: Source["status"]) => ({ id, enabled, status }) as Source;

describe("Market source grouping", () => {
  it("lists sources in status bands in display order, leaving empty bands out", () => {
    const groups = groupsOf([
      source("off", false, "ok"),
      source("used", true, "ok"),
      source("key", true, "needs-key"),
      source("down", true, "unreachable"),
    ]);
    expect(groups.map(group => [group.label, group.sources.map(item => item.id)])).toEqual([
      ["Needs attention", ["down"]],
      ["In use", ["used"]],
      ["Not set up", ["key"]],
      ["Off", ["off"]],
    ]);
  });
});
