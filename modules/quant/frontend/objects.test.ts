import { describe, expect, it, vi } from "vitest";
import { ContractError } from "@talyx/sdk";
import {
  EVENT_READ_EVERY, dataReady, dataSummary, detailText, holdSubscriptions, legacyArchiveFromError,
  monthsBack, normalizeObjectDetail, normalizeObjectSummary, normalizeParameter, rangeLabel,
  runStageText, serializeDataSettings, throttle, unlessUnloaded, type Instrument,
} from "./objects";
import { parseOpenTarget, readShellState } from "./QuantShell";
import { formatNumber } from "./format";

const now = new Date("2026-10-31T08:00:00Z");

describe("Quant shell data settings", () => {
  it("describes live progress without exposing worker keys", () => {
    expect(runStageText("fetching_bars")).toBe("Fetching prices");
    expect(runStageText("simulating")).toBe("Backtesting");
    expect(runStageText("unknown_internal_stage")).toBe("Running");
  });

  it("keeps the precise source of a review notebook including when the project no longer exists", () => {
    const fromRun = {runId: "rerun-in-B", cell: 0};
    const detail = normalizeObjectDetail({kind: "notebook", objectId: "book", name: "Renamed", settings: {fromRun}});
    expect(detail.settings.fromRun).toEqual(fromRun);
    expect(readShellState({runId: fromRun.runId, view: "results"})).toEqual(parseOpenTarget("run:rerun-in-B"));
  });

  it("names a range that ends today or yesterday by its length, any other by its dates", () => {
    expect(rangeLabel(monthsBack(24, now), "2026-10-30", now)).toBe("2Y");
    expect(rangeLabel(monthsBack(6, now), "2026-10-31", now)).toBe("6M");
    expect(rangeLabel(monthsBack(24, now), "2026-09-30", now)).toBe(`${monthsBack(24, now)} – 2026-09-30`);
  });

  it("summarises complete settings including string symbols from presets", () => {
    const instrument = {displaySymbol: "BTC/USDT"} as Instrument;
    expect(dataSummary({symbols: [{instrument}], timeframe: "1h"})).toBeNull();
    expect(dataSummary({symbols: [{instrument}, {instrument}, {instrument}], timeframe: "1h", since: "2025-01-01", until: "2025-06-30"}))
      .toBe("BTC/USDT +2 1h · Jan 2025 – Jun 2025");
    expect(dataSummary({symbols: ["US:SPY"] as never, timeframe: "1d", since: "2025-01-01", until: "2025-06-30"}))
      .toBe("SPY each day · Jan 2025 – Jun 2025");
  });

  it("summarises a research list by name and size, and the code's own rule", () => {
    const lists = [{id: "l", name: "US ten", count: 10, createdAt: 0, updatedAt: 0}];
    expect(dataSummary({list: "l", timeframe: "1d", since: "2025-01-01", until: "2025-06-30"}, lists)).toBe("US ten (10) each day · Jan 2025 – Jun 2025");
    expect(dataSummary({universe: "code", timeframe: "1d", since: "2025-01-01", until: "2025-06-30"})).toBe("Rule in the code each day · Jan 2025 – Jun 2025");
    expect(dataReady({list: "l", timeframe: "1d", since: "2025-01-01", until: "2025-06-30"})).toBe(true);
    expect(dataReady({timeframe: "1d", since: "2025-01-01", until: "2025-06-30"})).toBe(false);
  });
});

describe("Quant shell numbers, parameters, and errors", () => {
  it("shows error details as dates and ranges, never raw milliseconds", () => {
    expect(detailText({start: 1730332800000, end: 1793401200000})).toBe("2024-10-31 00:00 – 2026-10-30 23:00");
    expect(detailText([{from: 1793401200000, to: 1793491199999}])).toBe("2026-10-30 23:00 – 2026-10-31 23:59");
    expect(detailText(0.0005)).toBe("0.0005");
  });

  it("never writes numbers in scientific notation", () => {
    expect(formatNumber(1.23e-7)).toBe("0.000000123");
    expect(formatNumber(2.5e16)).toBe("25,000,000,000,000,000");
  });

  it("normalizes backend AST parameter kinds cleanly", () => {
    expect(normalizeParameter({name: "fast", kind: "param", default: 10, min: 2, max: 100}).type).toBe("int");
    expect(normalizeParameter({name: "risk", kind: "param", default: 0.5, step: 0.1}).type).toBe("float");
    expect(normalizeParameter({name: "shorts", kind: "param", default: true}).type).toBe("bool");
    expect(normalizeParameter({name: "mode", kind: "choice", default: "ema", options: ["sma", "ema"]})).toMatchObject({
      type: "choice",
      options: [{value: "sma", label: "sma"}, {value: "ema", label: "ema"}],
    });
  });

  it("normalizes backend start/end dates into since/until for DataSettings", () => {
    const normalized = normalizeObjectDetail({
      objectId: "str_1",
      kind: "strategy",
      name: "MA Cross",
      workspaceId: "ws",
      settings: {data: {symbols: ["US:SPY"], timeframe: "1d", start: "2024-06-01", end: "latest"}},
    });
    expect(normalized.settings.data.since).toBe("2024-06-01");
    expect(normalized.settings.data.until).toBe("latest");
    expect(dataReady(normalized.settings.data)).toBe(true);
  });

  it("extracts legacyArchive metadata from not_found error details and ContractError.value.details", () => {
    const err = {details: {legacyArchive: {hasLegacyArchive: true, archivePath: "user/module-files/quant/archive-v0.3"}}};
    expect(legacyArchiveFromError(err)).toEqual({
      hasLegacyArchive: true,
      archivePath: "user/module-files/quant/archive-v0.3",
      manifestPath: null,
    });
    const contractErr = new ContractError({
      code: "not_found",
      message: "Object was not found.",
      details: {
        legacyArchive: {
          hasLegacyArchive: true,
          archivePath: "user/module-files/quant/archive-v0.3",
          manifestPath: "user/module-files/quant/archive-v0.3/manifest.json",
        },
      },
    });
    expect(legacyArchiveFromError(contractErr)).toEqual({
      hasLegacyArchive: true,
      archivePath: "user/module-files/quant/archive-v0.3",
      manifestPath: "user/module-files/quant/archive-v0.3/manifest.json",
    });
    expect(legacyArchiveFromError({details: {}})).toBeNull();
  });

  it("serializeDataSettings emits explicit nulls for inactive universe keys, clears freezeId, and normalizes index (D1/D2)", () => {
    const aapl = {instrumentId: "vi2_aapl", symbol: "AAPL", displaySymbol: "AAPL", venueId: "US"} as Instrument;
    const symPayload = serializeDataSettings({symbols: [{instrument: aapl}], timeframe: "1d", since: "2024-01-01", until: "latest"});
    expect(symPayload.list).toBeNull();
    expect(symPayload.listId).toBeNull();
    expect(symPayload.index).toBeNull();
    expect(symPayload.universe).toBeNull();
    expect(symPayload.freezeId).toBeNull();
    expect(symPayload.start).toBe("2024-01-01");
    expect(symPayload.end).toBe("latest");

    const listPayload = serializeDataSettings({list: "list_1", timeframe: "1d", since: "2024-01-01", until: "latest"});
    expect(listPayload.list).toBe("list_1");
    expect(listPayload.symbols).toBeNull();
    expect(listPayload.index).toBeNull();

    const spx = {instrumentId: "vi2_spx", symbol: "^GSPC", displaySymbol: "S&P 500", venueId: "US"} as Instrument;
    const idxPayload = serializeDataSettings({index: {instrument: spx, asOf: 1704067200000}, timeframe: "1d"});
    expect(idxPayload.symbols).toBeNull();
    expect(idxPayload.list).toBeNull();
    expect((idxPayload.index as Record<string, unknown>).symbol).toBe("vi2_spx");
    expect((idxPayload.index as Record<string, unknown>).at).toBe(1704067200000);
  });

  it("normalizeObjectSummary maps published version and library badge from backend summary (D5)", () => {
    const row = normalizeObjectSummary({
      objectId: "sig_1",
      kind: "signal",
      name: "Mom 20d",
      workspaceId: "ws-1",
      runsCount: 3,
      representativeRun: {runId: "r1", number: 2, published: true, version: "v1", numbers: {rankIc: 0.04}},
      library: {versions: [{versionId: "sv_1", version: 1, state: "fixed", auto: false}], text: "v1"},
    }, "ws-1");
    expect(row.runsCount).toBe(3);
    expect(row.representative.how).toBe("published");
    expect(row.representative.version).toBe("v1");
    expect(row.library?.text).toBe("v1");
  });
});

describe("Quant shell canonical openTarget and state", () => {
  it("parses all canonical openTarget formats", () => {
    expect(parseOpenTarget("home")).toEqual({});
    expect(parseOpenTarget("research")).toEqual({});
    expect(parseOpenTarget("objects")).toEqual({objects: true});
    expect(parseOpenTarget("packages")).toEqual({packages: true});
    expect(parseOpenTarget("library")).toEqual({library: true});
    expect(parseOpenTarget("library:si_123")).toEqual({library: true, itemId: "si_123"});
    expect(parseOpenTarget("library:si_123:sv_456")).toEqual({library: true, itemId: "si_123", versionId: "sv_456"});
    expect(parseOpenTarget("object:str_abc")).toEqual({objectId: "str_abc"});
    expect(parseOpenTarget("run:run-99")).toEqual({runId: "run-99", view: "results"});
  });

  it("drops the old research shell's panel state so such a panel opens on the home", () => {
    expect(readShellState({workId: "w", runId: "r", objectId: "o"})).toEqual({});
    expect(readShellState({objectId: "o", tab: "trades", view: "work"})).toEqual({objectId: "o", tab: "trades", view: "work"});
    expect(readShellState({objectId: "library:si_1:sv_2"})).toEqual({library: true, itemId: "si_1", versionId: "sv_2"});
    expect(readShellState(null)).toEqual({});
  });
});

describe("reading again on events", () => {
  it("follows a run that reports every 0.2 s once a second, and the last report always shows", () => {
    vi.useFakeTimers({now: 0});
    try {
      const reads: number[] = [];
      const changed = throttle(() => reads.push(Date.now()));
      expect(EVENT_READ_EVERY).toBe(1000);
      for (let at = 0; at <= 3000; at += 200) {changed(); vi.advanceTimersByTime(200);}
      vi.advanceTimersByTime(EVENT_READ_EVERY);
      expect(reads).toEqual([0, 1000, 2000, 3000, 4000]);
      for (let index = 1; index < reads.length; index++) expect(reads[index] - reads[index - 1]).toBeGreaterThanOrEqual(EVENT_READ_EVERY);
    } finally {vi.useRealTimers();}
  });

  it("reads at once after a quiet spell and drops a pending read when cancelled", () => {
    vi.useFakeTimers({now: 0});
    try {
      const reads: number[] = [];
      const changed = throttle(() => reads.push(Date.now()));
      changed();
      vi.advanceTimersByTime(5000);
      changed();
      expect(reads).toEqual([0, 5000]);
      vi.advanceTimersByTime(300);
      changed();
      changed.cancel();
      vi.advanceTimersByTime(5000);
      expect(reads).toEqual([0, 5000]);
    } finally {vi.useRealTimers();}
  });
});

describe("A page's subscriptions when its panel unloads", () => {
  it("closing or subscribing while the panel's module scope is gone leaves no unhandled rejection", async () => {
    const unloaded = Object.assign(new Error("The panel provider is not active."), {code: "provider_unloaded"});
    const rejections: unknown[] = [];
    const listen = (reason: unknown) => {rejections.push(reason);};
    process.on("unhandledRejection", listen);
    try {
      const closed: string[] = [];
      const held = holdSubscriptions();
      held.keep(Promise.resolve({close: () => {closed.push("first"); return Promise.reject(unloaded);}}));
      held.keep(Promise.reject(unloaded));
      await Promise.resolve(); await Promise.resolve();
      held.close();
      expect(held.live()).toBe(false);
      held.keep(Promise.resolve({close: () => {closed.push("late"); return Promise.reject(unloaded);}}));
      await new Promise(resolve => setTimeout(resolve, 20));
      expect(closed).toEqual(["first", "late"]);
      expect(rejections).toEqual([]);
    } finally {process.off("unhandledRejection", listen);}
    expect(() => unlessUnloaded(Object.assign(new Error("x"), {code: "handler_error"}))).toThrow("x");
  });
});
