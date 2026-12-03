import { describe, expect, it } from "vitest";
import type { DataSettings, Instrument } from "../objects";
import { DEFAULT_RUN } from "./api";
import { fitGroups, type Draft } from "./draft";

const symbols = (length: number): DataSettings => ({symbols: Array.from({length}, (_, i) => ({instrument: {instrumentId: String(i)} as Instrument}))});
const index: DataSettings = {index: {instrument: {instrumentId: "CSI300"} as Instrument}};
const draft: Draft = {formula: "", run: DEFAULT_RUN, params: {}, text: {}};

describe("equal factor groups", () => {
  it("repairs an existing five-group draft with two symbols", () => {
    expect(fitGroups(draft, symbols(2)).run.grouping.count).toBe(2);
  });
  it("follows additions and removals, bounded by the engine's range", () => {
    for (const [before, after, count] of [[3, 2, 2], [2, 3, 3], [3, 1, 2], [50, 51, 50]]) {
      expect(fitGroups(draft, symbols(after), symbols(before)).run.grouping.count).toBe(count);
    }
  });
  it("restores quintiles for an index while keeping unrelated sweep axes", () => {
    const two = fitGroups(draft, symbols(2));
    const next = fitGroups({...two, text: {groups: "2", holding: "1,5"}}, index, symbols(2));
    expect(next.run.grouping.count).toBe(5);
    expect(next.text).toEqual({holding: "1,5"});
  });
  it("keeps manual groups when only the data period changes and leaves sign grouping alone", () => {
    const two = fitGroups(draft, symbols(2));
    expect(fitGroups(two, {...symbols(6), since: "2020-01-01"}, symbols(6))).toBe(two);
    const sign: Draft = {...draft, run: {...draft.run, grouping: {...draft.run.grouping, method: "sign"}}};
    expect(fitGroups(sign, symbols(2), index)).toBe(sign);
  });
});
