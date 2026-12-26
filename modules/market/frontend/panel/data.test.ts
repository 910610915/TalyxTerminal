import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { datasetsOf, heldBySource, kindLabel, marketCall, readSeries, seriesOf, sourceOf, tasksOf, testResultOf, type DatasetRow, type JobRow, type Library, type LibraryRow, type SourceRow } from "./data";

const row = (symbol: string, extra: Partial<LibraryRow> = {}): LibraryRow => ({
  instrumentId: `vi2_${symbol}`, symbol, venue: "US", kind: "ohlcv", timeframe: "1d", priceBasis: "last", rows: 252, first: "2024-01-02", last: "2024-12-31", gaps: 0,
  bytes: 9000, source: "yfinance", status: "current", name: `${symbol} Inc.`, delistedAt: null, importId: null, former: null, ...extra,
});
const dataset = (id: string, extra: Partial<DatasetRow>): DatasetRow => ({
  id, dataset: "US", kind: "ohlcv", timeframe: "1d", importId: null, instruments: 1, rows: 252, bytes: 9000, fillableGaps: 0, first: "2024-01-02",
  last: "2024-12-31", sources: ["yfinance"], statuses: { current: 1 }, held: [["yfinance", 1, 9000]], density: [], ...extra,
});
const imports = [{ importId: "us-minute-1a2b3c4d", name: "us-minute", createdAt: "0", rows: 252 }];
/** The library answer as the backend sends it: one row a dataset, no series. */
const library: Library = { now: "0", imports, datasets: [
  dataset("okx|ohlcv|1m", { dataset: "okx", timeframe: "1m", rows: 1440, sources: ["okx"], first: "2024-11-04T00:00:00Z", last: "2024-11-04T23:59:00Z", held: [["okx", 1, 9000]] }),
  dataset("import:us-minute-1a2b3c4d", { kind: "import:us-minute-1a2b3c4d", importId: "us-minute-1a2b3c4d", sources: ["import:us-minute-1a2b3c4d"], held: [] }),
  dataset("US|ohlcv|1d", { instruments: 3, rows: 756, fillableGaps: 2, bytes: 27000, statuses: { current: 2, delisted: 1 }, held: [["yfinance", 3, 27000]] }),
] };

describe("the Market panel's rows from Market's library", () => {
  it("shows Market's datasets in the panel's order and words, and what each source holds", () => {
    const sets = datasetsOf(library, { yfinance: "Yahoo Finance", okx: "OKX" });
    expect(sets.map(set => [set.market, set.kind, set.instruments, set.rows, set.gaps, set.sources, set.count.delisted])).toEqual([
      ["US stocks", "Daily", 3, 756, 2, ["Yahoo Finance"], 1],
      ["OKX", "1 minute", 1, 1440, 0, ["OKX"], 0],
      ["Imported", "us-minute", 1, 252, 0, ["us-minute"], 0],
    ]);
    expect(heldBySource(library)).toEqual({ okx: [{ label: "OKX · 1 minute", count: 1, bytes: 9000 }], yfinance: [{ label: "US stocks · Daily", count: 3, bytes: 27000 }] });
  });

  it("reads an opened dataset's series page by page", async () => {
    const all = [row("AAPL"), row("MSFT", { gaps: 2 }), row("SIVB", { status: "delisted", delistedAt: "1678406400000000000", former: [{ code: "SIVBQ", until: null }] })];
    const columns = Object.keys(all[0]!) as (keyof LibraryRow)[];
    const asked: unknown[] = [];
    const ctx = { routes: { fetch: async (_route: string, init: { body: string }) => {
      const value = JSON.parse(init.body) as { offset: number };
      asked.push(value);
      const page = all.slice(value.offset, value.offset + 2);
      return { ok: true, json: async () => ({ series: { columns, rows: page.map(item => columns.map(name => item[name])) }, next: value.offset + 2 < all.length ? value.offset + 2 : null }) };
    } } } as unknown as ModuleContext;
    const rows = await readSeries(ctx, { dataset: "US|ohlcv|1d" });
    expect(asked).toEqual([
      { op: "library", language: "en", dataset: "US|ohlcv|1d", offset: 0 },
      { op: "library", language: "en", dataset: "US|ohlcv|1d", offset: 2 },
    ]);
    const series = seriesOf(rows, library, { yfinance: "Yahoo Finance" }, new Set());
    expect(series.map(item => item.code)).toEqual(["AAPL", "MSFT", "SIVB"]);
    const sivb = series.find(item => item.code === "SIVB")!;
    expect([sivb.status, sivb.statusText, sivb.identity?.[0]?.code]).toEqual(["delisted", "Last traded 2023-03-10", "SIVBQ"]);
  });

  it("names periods, jobs and test answers in the panel's words", () => {
    expect(["1d", "1m", "5m", "1h", "4h"].map(tf => kindLabel("ohlcv", tf))).toEqual(["Daily", "1 minute", "5 minutes", "1 hour", "4 hours"]);
    expect(kindLabel("funding_rate", "8h")).toBe("Funding");
    const job: JobRow = { jobId: "job_1", state: "interrupted", createdAt: "0", request: { targets: [{ index: "^GSPC" }], targetCount: 1, kinds: [{ kind: "bars", timeframe: "1d" }], start: "2016-01-01" },
      done: 8, total: 20, rows: 2016, bytes: 70000, failed: 0, waitingFor: null, waitingUntil: null, interruption: "workspace_closed" };
    expect(tasksOf([job, { ...job, jobId: "job_2", state: "completed" }, { ...job, jobId: "job_3", state: "cancelled" }]))
      .toEqual([
        expect.objectContaining({ id: "job_1", state: "interrupted", title: "^GSPC members · Daily · from 2016-01-01", text: "Interrupted" }),
        expect.objectContaining({ id: "job_3", state: "cancelled", text: "Cancelled" }),
      ]);
    expect(tasksOf([{ ...job, jobId: "job_3", state: "cancelled" }], new Set(), new Set(["job_3"]))).toEqual([]);
    // An update the user started here stays listed once done, with what it added, until dismissed.
    const done: JobRow = { ...job, jobId: "job_4", state: "completed", done: 3, total: 3, rows: 0, bytes: 0 };
    expect(tasksOf([done])).toEqual([]);
    expect(tasksOf([done], new Set(["job_4"]))).toEqual([expect.objectContaining({ id: "job_4", state: "done", text: "Done" })]);
    expect(tasksOf([{ ...done, rows: 12_500, bytes: 600_000 }], new Set(["job_4"]))[0]!.text).toBe("Done");
    expect(tasksOf([{ ...done, failed: 1 }], new Set(["job_4"]))[0]).toEqual(expect.objectContaining({ state: "failed", text: "Failed (1 items)" }));
    // A 100%-failed job with state="failed" stays visible even without being in `started`, carrying failure details.
    const failedJob: JobRow = {
      ...job,
      jobId: "job_fail",
      state: "failed",
      done: 0,
      total: 2,
      failed: 2,
      failures: [{ target: "AAPL", kind: "bars:1d", problem: { code: "payment_required", message: "HTTP 402" } }],
    };
    expect(tasksOf([failedJob])).toEqual([
      expect.objectContaining({
        id: "job_fail",
        state: "failed",
        failed: 2,
        canRetry: true,
        failures: [{ target: "AAPL", kind: "bars:1d", problem: { code: "payment_required", message: "HTTP 402" } }],
      }),
    ]);
    expect(tasksOf([{ ...failedJob, canRetry: false }])[0]!.canRetry).toBe(false);
    // A job of many targets is listed by its first and a count (the list is polled; it does not carry them all).
    expect(tasksOf([{ ...job, request: { ...job.request, targets: [{ symbol: "AAPL" }], targetCount: 1058 } }])[0]!.title).toBe("AAPL +1057 · Daily · from 2016-01-01");
    expect(testResultOf({ source: "okx", latencyMs: 52, unreachable: null, httpStatus: null, passed: 7, failed: [] })).toEqual({ ms: 52 });
    expect(testResultOf({ source: "bybit", latencyMs: null, unreachable: "http_error", httpStatus: 451, passed: 0, failed: [] }).fail).toBe("Blocked in your region");
    expect(testResultOf({ source: "alpaca", latencyMs: null, unreachable: "key_rejected", httpStatus: 403, passed: 0, failed: [] }).fail).toBe("Key rejected");
    expect(testResultOf({ source: "sharadar", latencyMs: null, unreachable: "unsubscribed", httpStatus: 403, passed: 0, failed: [] }).fail).toBe("Needs a paid plan");
    expect(testResultOf({ source: "databento", latencyMs: null, unreachable: "unsubscribed", httpStatus: 402, passed: 0, failed: [] }).fail).toBe("Needs a paid plan");
    expect(testResultOf({ source: "ib", latencyMs: null, unreachable: "local_program_off", httpStatus: null, passed: 0, failed: [] }).tone).toBe("off");
    expect(testResultOf({ source: "ib", latencyMs: null, unreachable: "local_program_off", httpStatus: null, passed: 0, failed: [] }).fail).toBe("Program not running");
    expect(testResultOf({ source: "tushare", latencyMs: null, unreachable: "key_missing", httpStatus: null, passed: 0, failed: [] }).fail).toBe("Needs key");
    expect(testResultOf({ source: "okx", latencyMs: 52, unreachable: null, httpStatus: null, passed: 6, failed: [{ check: "funding", detail: "empty" }] }))
      .toEqual({ ms: 52, fail: "1 checks failed", detail: "funding: empty", tone: "watch" });
  });

  it("reads a source's last test as write_source answered it", () => {
    const test = { source: "bybit", latencyMs: null, unreachable: "http_error", httpStatus: 403, passed: 0, failed: [] };
    const row: SourceRow = { source: { sourceId: "bybit", name: "Bybit" }, state: "working", problem: null, keyConfigured: null, paid: false,
      enabled: true, credentials: "none", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: { tests: [test], changed: false } };
    expect(sourceOf(row).lastTest).toEqual(test);
    expect(testResultOf(sourceOf(row).lastTest!).fail).toBe("Blocked in your region");
    expect(sourceOf({ ...row, lastTest: null }).lastTest).toBeNull();
  });

  it("says Connected only for a source that answered; one nothing has reached yet is not tested", () => {
    const row: SourceRow = { source: { sourceId: "bybit", name: "Bybit" }, state: "untested", problem: null, keyConfigured: null, paid: false,
      enabled: true, credentials: "none", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: null };
    expect([sourceOf(row).status, sourceOf(row).statusText]).toEqual(["untested", "Not tested"]);
    expect([sourceOf({ ...row, state: "working" }).status, sourceOf({ ...row, state: "working" }).statusText]).toEqual(["ok", "Connected"]);
  });

  it("names why a source did not get through and when Market tries it again", () => {
    const at = new Date(2026, 10, 28, 14, 5, 30);
    const row: SourceRow = { source: { sourceId: "okx", name: "OKX" }, state: "failing", keyConfigured: null, paid: false, enabled: true,
      problem: { code: "source_unavailable", message: "okx answered HTTP 502", status: 502, retryAt: String(BigInt(at.getTime()) * 1_000_000n) },
      credentials: "none", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: null };
    const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
    expect([sourceOf(row).status, sourceOf(row).statusText]).toEqual(["unreachable", `Unreachable, retrying at ${time}`]);
    expect(sourceOf({ ...row, problem: { ...row.problem!, retryAt: null } }).statusText).toBe("Can't reach OKX. Check your network or proxy.");
    const alpaca403: SourceRow = { source: { sourceId: "alpaca", name: "Alpaca" }, state: "failing", keyConfigured: true, paid: true, enabled: true,
      problem: { code: "unauthorized", message: "Alpaca rejected the key", status: 403, retryAt: null },
      credentials: "required", localGateway: false, coverage: [], settings: { schema: [], values: {} }, lastTest: null };
    expect([sourceOf(alpaca403).status, sourceOf(alpaca403).statusText]).toEqual(["key-rejected", "Alpaca rejected the key"]);
  });
});

describe("the panel's calls to Market's public actions", () => {
  const context = (states: unknown[]) => {
    const tasks = [...states];
    const call = vi.fn(async (name: string) => name === "platform.tasks.get" ? tasks.shift() : { taskId: "task-1" });
    return { ctx: { actions: { call } } as unknown as ModuleContext, call };
  };

  it("waits for the task the action started (platform.tasks.get) and answers its result", async () => {
    const { ctx, call } = context([{ state: "running" }, { state: "completed", result: { tests: [], changed: false } }]);
    vi.useFakeTimers();
    const answer = marketCall(ctx, "write_source", { operation: { op: "test_all" } });
    await vi.runAllTimersAsync();
    vi.useRealTimers();
    await expect(answer).resolves.toEqual({ tests: [], changed: false });
    expect(call.mock.calls.map(([name, input]) => [name, input])).toEqual([
      ["market.write_source", { operation: { op: "test_all" } }], ["platform.tasks.get", { taskId: "task-1" }], ["platform.tasks.get", { taskId: "task-1" }]]);
  });

  it("answers a failed task with the task's error", async () => {
    const { ctx } = context([{ state: "failed", sequence: 1, error: { code: "invalid_input", message: "No folder" } }]);
    await expect(marketCall(ctx, "export", {} as never)).rejects.toEqual({ code: "invalid_input", message: "No folder" });
  });

  it("cancels the active backend task via platform.tasks.cancel when AbortSignal aborts (M-01)", async () => {
    const cancelledIds: string[] = [];
    const call = vi.fn(async (name: string, input: Record<string, unknown>) => {
      if (name === "market.fetch") return { taskId: "paid-task-42" };
      if (name === "platform.tasks.get") return { state: "running" };
      if (name === "platform.tasks.cancel") {
        cancelledIds.push(String(input.taskId));
        return { cancelled: true };
      }
      return {};
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;
    const ac = new AbortController();
    const promise = marketCall(ctx, "fetch", { symbols: ["US:AAPL"], billing: "paid" } as never, ac.signal);
    // Let market.fetch + initial tasks.get resolve so we enter the abortable sleep
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    ac.abort();
    await expect(promise).rejects.toMatchObject({ name: "AbortError" });
    expect(cancelledIds).toEqual(["paid-task-42"]);
  });
});
