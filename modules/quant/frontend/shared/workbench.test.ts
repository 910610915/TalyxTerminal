import {describe, expect, it} from "vitest";
import {dataChanged, dataDiffEntries, pythonJsonDumpsSorted, reviewName, sourceIdentityDigest} from "./Workbench";
import {computePaneLayout, nextPreferredAfterToggle} from "./panes";
import {flatWeightLabel} from "../allocation/api";
import type {DataSettings} from "../objects";

describe("Research workbench identities", () => {
  it("keeps the draft distinct after changes to just dates, adjustment, interval or universe", () => {
    const initial: DataSettings = {list: "equities", timeframe: "1d", since: "2024-01-01", until: "latest"};
    expect(dataChanged({...initial}, initial)).toBe(false);
    expect(dataChanged({...initial, list: undefined, listId: "equities"}, initial)).toBe(false);
    for (const change of [{since:"2025-01-01"}, {until:"2025-12-31"}, {adjustment:"raw"}, {timeframe:"1h"}, {list:"funds"}] as const) {
      expect(dataChanged({...initial, ...change}, initial)).toBe(true);
    }
    // Default adjustment (undefined) matches explicit "split_dividend", and legacy start/end aliases normalize cleanly.
    expect(dataChanged({...initial, adjustment: "split_dividend"}, initial)).toBe(false);
    expect(dataChanged(initial, {list: "equities", timeframe: "1d", start: "2024-01-01", end: "latest"} as unknown as DataSettings)).toBe(false);

    const diffs = dataDiffEntries({...initial, since: "2025-01-01", adjustment: "raw"}, initial);
    expect(diffs.map(d => d.label)).toEqual(["Period", "Adjustment"]);
    expect(diffs[1]).toMatchObject({before: "Split & dividend", after: "Raw"});
  });

  it("matches Python json.dumps(sort_keys=True) and SHA-256 project digest", async () => {
    expect(pythonJsonDumpsSorted({"b.py": "2", "a.py": "1"})).toBe('{"a.py": "1", "b.py": "2"}');
    expect(pythonJsonDumpsSorted({"策略.py": "abc"})).toBe('{"\\u7b56\\u7565.py": "abc"}');
    // Astral Unicode code point U+1F600 (> U+E000) must sort after U+E000, matching Python str ordering.
    expect(pythonJsonDumpsSorted({"\u{1f600}": "2", "\ue000": "1"})).toBe('{"\\ue000": "1", "\\ud83d\\ude00": "2"}');
    const digest = await sourceIdentityDigest({"strategy.py": "deadbeef"});
    expect(digest).toMatch(/^[0-9a-f]{64}$/);
  });

  it("keeps both side panes collapsed by default in narrow overlay mode and closes without flipping", () => {
    const narrowCode = computePaneLayout({
      width: 520, setupWidth: 300, codeRatio: 0.36, side: "setup", view: "work",
      mode: "code", preferred: null, editorHidden: false,
    });
    expect(narrowCode.overlay).toBe(true);
    expect(narrowCode.setupOpen).toBe(false);
    expect(narrowCode.codeOpen).toBe(false);

    const narrowCodeOpen = computePaneLayout({
      width: 520, setupWidth: 300, codeRatio: 0.36, side: "setup", view: "work",
      mode: "code", preferred: "code", editorHidden: false,
    });
    expect(narrowCodeOpen.codeOpen).toBe(true);
    expect(narrowCodeOpen.setupOpen).toBe(false);

    expect(nextPreferredAfterToggle("code", false, true)).toBeNull();
    expect(nextPreferredAfterToggle("setup", false, true)).toBeNull();
    expect(nextPreferredAfterToggle("code", false, false)).toBe("setup");
  });

  it("retains both run number and combination in the name of a new review", () => {
    expect(reviewName("Test", 3, "Fast 12")).toBe("Test #3 · Fast 12");
    expect(reviewName("Test", 3)).toBe("Test #3");
    const title = reviewName("策略".repeat(60), 11, "Fast 12");
    expect(Array.from(title).length).toBeLessThanOrEqual(120);
    expect(title).toMatch(/#11 · Fast 12$/);
  });

  it("replaces only a constant 100% series with the holding name", () => {
    const flat = {name:"Funds", y:[100,100]};
    expect(flatWeightLabel({data:[flat]})).toBe("Funds");
    expect(flatWeightLabel({data:[{...flat, y:[90,100]}]})).toBeNull();
    expect(flatWeightLabel({data:[flat, {name:"Cash", y:[0,0]}]})).toBeNull();
    expect(flatWeightLabel(null)).toBeNull();
  });
});
