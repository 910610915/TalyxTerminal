import { describe, expect, it } from "vitest";
import { dataWindowRows } from "./indicatorText";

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
