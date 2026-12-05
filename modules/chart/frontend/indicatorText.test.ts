import { describe, expect, it } from "vitest";
import { dataWindowRows, displayIndicator, indicatorGuide } from "./indicatorText";
import type { CatalogEntry } from "./wire";

describe("the indicator picker's hover guide", () => {
  const entry: CatalogEntry = { source: "builtin", id: "sma", title: "SMA", shortTitle: "SMA",
    description: "", category: "", overlay: true, digest: "", inputs: [], alertConditions: [], visibleRange: false };

  it("gives every installed built-in script a daily-chart explanation", () => {
    const scripts = Object.keys(import.meta.glob("../backend/builtin/*.py", { query: "?raw" }));
    expect(scripts.length).toBeGreaterThan(0);
    for (const path of scripts) {
      const id = path.split("/").pop()!.replace(/\.py$/, "");
      const guide = indicatorGuide(displayIndicator({ ...entry, id }));
      expect(guide, id).toContain("On a daily chart · ");
    }
  });

  it("reads calculation defaults from the catalog and leaves custom indicators and errors alone", () => {
    const inputs = [{ id: "length", title: "Period", type: "int", default: 37 },
      { id: "shade", title: "Line color", type: "color", default: "#abcdef" }];
    const guide = indicatorGuide(displayIndicator({ ...entry, inputs }));
    expect(guide).toContain("Period 37");
    expect(guide).not.toContain("#abcdef");
    expect(indicatorGuide({ ...entry, source: "user" })).toBeUndefined();
    expect(indicatorGuide({ ...entry, error: "Script error" })).toBeUndefined();
  });
});

describe("the data window's indicator rows", () => {
  it("lists a plotcandle's open, high, low and close one by one, beside the plots", () => {
    const meta = [{ id: "OI", kind: "candle", title: "OI" }, { id: "Change", kind: "plot", title: "Change" }, { id: "Hidden", kind: "plot", display: "none" },
      { id: "bg", kind: "bgcolor" }];
    const values = { "OI (open)": [10, 11], "OI (high)": [12, 13], "OI (low)": [9, 10], "OI (close)": [11, 12], Change: [1, null] };
    expect(dataWindowRows("user", meta, values, 1).map(row => [row.label, row.value])).toEqual([
      ["Open", 11], ["High", 13], ["Low", 10], ["Close", 12], ["Change", null]]);
  });
  it("names each candle output's parts by its title when there are several", () => {
    const meta = [{ id: "A", kind: "candle", title: "A" }, { id: "B", kind: "bar", title: "B" }];
    expect(dataWindowRows("user", meta, {}, 0).map(row => row.label)).toEqual(["A Open", "A High", "A Low", "A Close", "B Open", "B High", "B Low", "B Close"]);
  });
});
