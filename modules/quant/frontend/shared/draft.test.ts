import { describe, expect, it, vi } from "vitest";
import { ContractError } from "@talyx/sdk";
import { Draft, draftFailureMessage } from "./draft";
import { pendingDraftLines } from "./DraftError";
import { allPages, selectRun } from "./pages";
import { parseRows } from "./CodeSetting";
import type { Api, ObjectDetail, ResearchPatch } from "../objects";

const base = {
  id: "a",
  version: 1,
  projectDigest: "d1",
  parameters: [],
  settings: { data: { since: "2024-01-01", until: "latest", timeframe: "1d" }, params: { lookback: 252 }, account: {} },
} as unknown as ObjectDetail;

describe("research edits", () => {
  it("does not carry a cancelled picker update into the next edit after a rejection", async () => {
    const settings = vi.fn().mockRejectedValueOnce(new Error("bad selection")).mockResolvedValueOnce({...base,version:2});
    const draft = new Draft(base, {settings} as unknown as Api, vi.fn(), vi.fn());
    await expect(draft.save({data:{timeframe:"1h"}})).rejects.toThrow("bad selection");
    expect(draft.dirty).toBe(false);
    await draft.save({params:{fast:12}});
    expect(settings.mock.calls[1]).toEqual([base,{params:{fast:12}}]);
  });
  it("blocks stale submissions while an editor has invalid uncommitted text, even behind a closed pane", async () => {
    const reveal = vi.fn(() => "Fast window");
    const settings = vi.fn().mockResolvedValue({...base, version: 2});
    const draft = new Draft(base, {settings} as unknown as Api, vi.fn(), vi.fn());
    const clearField = draft.invalidField(reveal);
    expect(draft.dirty).toBe(true);
    const rejection = draft.flush();
    await expect(rejection).rejects.toThrow("Fast window");
    await expect(rejection.catch(draftFailureMessage)).resolves.toBeNull();
    expect(draftFailureMessage(new Error("Write failed"))).toBe("Write failed");
    expect(await draft.leave()).toBe(false);
    expect(reveal).toHaveBeenCalledTimes(2);
    expect(settings).not.toHaveBeenCalled();
    clearField();
    await draft.save({params:{fast:12}});
    expect(settings).toHaveBeenCalledWith(base, {params:{fast:12}});
  });
  it("keeps independent edits and prevents another section from clearing a validation failure", async () => {
    const settings = vi.fn().mockResolvedValue({...base, version: 2});
    const draft = new Draft(base, {settings} as unknown as Api, vi.fn(), vi.fn());
    draft.change({params: {window: 10}});
    draft.change({params: {budget: 80}}, "bad budget");
    draft.change({data: {timeframe: "1d"}});
    await expect(draft.flush()).rejects.toThrow("bad budget");
    expect(settings).not.toHaveBeenCalled();
    draft.change({params: {budget: 100}});
    await draft.flush();
    expect(settings).toHaveBeenCalledWith(base, {params: {window: 10, budget: 100}, data: {timeframe: "1d"}});
  });
  it("merges fields and waits for a second edit made during a delayed write", async () => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => {finish = resolve;});
    const settings = vi.fn(async (previous: ObjectDetail, _patch: ResearchPatch) => {
      await pending;
      return {...previous, version: previous.version + 1};
    });
    const received = vi.fn();
    const draft = new Draft(base, {settings} as unknown as Api, received, vi.fn());
    draft.change({formula: "$open"});
    draft.change({params: {n: 20}});
    const run = draft.flush();
    draft.change({run: {holding: 8}});
    const leave = draft.leave();
    draft.refresh({...base, version: 99});
    finish();
    expect((await run).version).toBe(3);
    expect(await leave).toBe(true);
    expect(settings.mock.calls).toEqual([[base, {formula: "$open", params: {n: 20}}],
      [{...base, version: 2}, {run: {holding: 8}}]]);
    expect(received).toHaveBeenCalledTimes(1);
    expect(draft.leave()).toBe(true);
  });
  it("keeps the failed draft, prevents running and never retries implicitly", async () => {
    const settings = vi.fn().mockRejectedValueOnce(new Error("changed")).mockResolvedValueOnce({...base, version: 2});
    const draft = new Draft(base, {settings} as unknown as Api, vi.fn(), vi.fn());
    draft.change({formula: "$close"});
    expect(await draft.leave()).toBe(false);
    const apply = vi.fn();
    await expect(draft.transform(apply)).rejects.toThrow("changed");
    expect(apply).not.toHaveBeenCalled();
    expect(settings).toHaveBeenCalledTimes(1);
    expect(draft.dirty).toBe(true);
    draft.refresh({...base, version: 99});
    await draft.retry();
    expect(settings.mock.calls[1]).toEqual([base, {formula: "$close"}]);
  });
  it("locates a requested run beyond the first page and never substitutes a missing one", async () => {
    const list = await allPages(async cursor => {
      const start = cursor ? Number(cursor) : 0;
      return {items: Array.from({length: start ? 2 : 38}, (_, i) => ({id: String(40 - start - i)})),
        nextCursor: start ? null : "38", total: 40};
    });
    expect(selectRun(list, "1")?.id).toBe("1");
    expect(selectRun(list, "0")).toBeNull();
  });
  it("recovers automatically after a non-conflict validation/write error once edited, while preserving version conflicts", async () => {
    vi.useFakeTimers();
    try {
      const invalidErr = new ContractError({
        code: "invalid_input",
        message: "Lookback must be 20 to 2520 whole trading days.",
        execution: "not_started",
        effects: "none",
      });
      const settings = vi.fn()
        .mockRejectedValueOnce(invalidErr)
        .mockResolvedValueOnce({ ...base, version: 2, settings: { ...base.settings, params: { lookback: 252 } } });
      const saved = vi.fn();
      const failed = vi.fn();
      const draft = new Draft(base, { settings } as unknown as Api, saved, failed);

      draft.change({ params: { lookback: -1 } });
      await expect(draft.flush()).rejects.toThrow("Lookback");
      expect(draft.failed).toBe(true);
      expect(draft.failureKind).toBe("validation");

      // Correcting the value clears the non-conflict error and re-schedules autosave automatically.
      draft.change({ params: { lookback: 252 } });
      expect(draft.failed).toBe(false);
      await vi.advanceTimersByTimeAsync(400);
      expect(settings).toHaveBeenCalledTimes(2);
      expect(settings.mock.calls[1][1]).toEqual({ params: { lookback: 252 } });
      expect(saved).toHaveBeenCalledTimes(1);

      // Version conflicts must NOT auto-retry on subsequent edits.
      const conflictErr = new ContractError({
        code: "conflict",
        message: "Version mismatch",
        execution: "not_started",
        effects: "none",
      });
      const conflictSettings = vi.fn().mockRejectedValueOnce(conflictErr).mockResolvedValueOnce({ ...base, version: 3 });
      const conflictDraft = new Draft(base, { settings: conflictSettings } as unknown as Api, vi.fn(), vi.fn());
      conflictDraft.change({ params: { lookback: 126 } });
      await expect(conflictDraft.flush()).rejects.toThrow("Version mismatch");
      expect(conflictDraft.failureKind).toBe("conflict");
      conflictDraft.change({ params: { lookback: 200 } });
      expect(conflictDraft.failed).toBe(true);
      await vi.advanceTimersByTimeAsync(400);
      expect(conflictSettings).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });
  it("does not schedule autosave for another section while params have a validation error", async () => {
    vi.useFakeTimers();
    try {
      const settings = vi.fn().mockResolvedValue({ ...base, version: 2 });
      const draft = new Draft(base, { settings } as unknown as Api, vi.fn(), vi.fn());
      draft.change({ params: { budget: 80 } }, "bad budget");
      draft.change({ data: { timeframe: "1h" } });
      await vi.advanceTimersByTimeAsync(500);
      expect(settings).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
  it("recovers when an in-flight non-conflict request fails after a newer valid edit arrived", async () => {
    let rejectFirst!: (reason: unknown) => void;
    const settings = vi.fn()
      .mockImplementationOnce(() => new Promise<ObjectDetail>((_resolve, reject) => { rejectFirst = reject; }))
      .mockResolvedValueOnce({ ...base, version: 2, settings: { ...base.settings, params: { lookback: 180 } } });
    const saved = vi.fn();
    const draft = new Draft(base, { settings } as unknown as Api, saved, vi.fn());
    draft.change({ params: { lookback: -5 } });
    const pendingFlush = draft.flush();
    draft.change({ params: { lookback: 180 } });
    rejectFirst(new ContractError({ code: "invalid_input", message: "bad lookback" }));
    const res = await pendingFlush;
    expect(res.version).toBe(2);
    expect(draft.failed).toBe(false);
    expect(settings).toHaveBeenCalledTimes(2);
    expect(saved).toHaveBeenCalledWith(expect.objectContaining({ version: 2 }));
  });
  it("formats pending draft differences human-readably without raw JSON, preserving zero caps and readable modes", () => {
    const lines = pendingDraftLines(base, {
      mode: "multi_factor",
      params: {
        lookback: 126,
        pool: [{ ticker: "SPY", group: "Funds" }],
        costs: [{ group: "Funds", bps: 5 }],
        group_limits: [{ group: "Funds", min: "0", max: "0" }],
      },
      data: { since: "2025-01-01", until: "latest", timeframe: "1h", adjustment: "raw" },
    });
    expect(lines.map(item => `${item.label}: ${item.before} -> ${item.after}`)).toEqual([
      "Mode: — -> Multi-factor",
      "Interval: 1d -> 1h",
      "Range: 2024-01-01 – latest -> 2025-01-01 – latest",
      "Prices: Split & dividend -> Raw",
      "Lookback: 252 -> 126",
      "Pool: — -> SPY",
      "Costs: — -> Funds 5 bps",
      "Group limit: — -> Funds 0–0%",
    ]);
    for (const line of lines) {
      expect(line.after).not.toMatch(/[\{\}\[\]"]/);
    }
  });
  it("preserves typed table cells and rejects missing columns", () => {
    expect(parseRows('[{"n":2,"x":true}]', ["n","x"])).toEqual([{n:2,x:true}]);
    expect(() => parseRows('[{"x":3}]', ["n","x"])).toThrow();
  });
});
