import { describe, expect, it } from "vitest";
import type { Instrument } from "@talyx/vocab";
import { formatInstrumentTitle } from "../chart/Legend";
import { isDrawingVisibleOnTimeframe } from "../chart/timeframes";
import type { Alert, ChartDocument, Fired } from "../wire";
import { formatAlertLogEntry } from "../rail/AlertsPanel";
import { normalizeAlertTimeframe, parseExpiryInput, replacePrimaryCondition, supportsFootprintAlertTimeframe } from "./AlertDialog";
import { encodeAudioBufferToWav } from "./audioEncode";
import { resolveRangeTimeframe } from "./BottomBar";
import { matchOperandSource, type Sources } from "./conditions";
import { supportsPriceBasis } from "./TopBar";

describe("Chart panel pure helpers: alerts, conditions, timeframes, audio, range", () => {
  it("normalizes alert timeframes, validates footprint timeframes, preserves conditions, and parses expiry", () => {
    expect(normalizeAlertTimeframe("1M")).toBe("1mo");
    expect(normalizeAlertTimeframe("3M")).toBe("3mo");
    expect(normalizeAlertTimeframe("4H")).toBe("4h");

    expect(supportsFootprintAlertTimeframe("1m")).toBe(true);
    expect(supportsFootprintAlertTimeframe("4h")).toBe(true);
    expect(supportsFootprintAlertTimeframe("1d")).toBe(true);
    expect(supportsFootprintAlertTimeframe("2d")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1w")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1M")).toBe(false);
    expect(supportsFootprintAlertTimeframe("1mo")).toBe(false);

    expect(replacePrimaryCondition(["c1", "c2", "c3"], "c1_edited")).toEqual(["c1_edited", "c2", "c3"]);
    expect(parseExpiryInput("")).toBeNull();
    expect(parseExpiryInput("   ")).toBeNull();
    expect(parseExpiryInput("2026-06-01T12:00")).toBeTypeOf("number");
  });

  it("matches indicator condition operands regardless of param key order", () => {
    const sources: Sources = new Map([
      ["ind:1:rsi", {
        label: "RSI",
        operand: { kind: "indicator", definition: { source: "builtin", id: "rsi" }, params: { a: 1, b: 2 }, output: "rsi" },
      }],
    ]);
    expect(matchOperandSource(
      { kind: "indicator", definition: { source: "builtin", id: "rsi" }, params: { b: 2, a: 1 }, output: "rsi" },
      sources,
    )).toBe("ind:1:rsi");
  });

  it("filters drawing visibility by per-timeframe rules", () => {
    expect(isDrawingVisibleOnTimeframe(undefined, "1d")).toBe(true);
    expect(isDrawingVisibleOnTimeframe({}, "15m")).toBe(true);
    const vis = {
      minutes: { enabled: true, from: 5, to: 30 },
      days: { enabled: false, from: 1, to: 365 },
      months: { enabled: true, from: 1, to: 12 },
    };
    expect(isDrawingVisibleOnTimeframe(vis, "15m")).toBe(true);
    expect(isDrawingVisibleOnTimeframe(vis, "1m")).toBe(false);
    expect(isDrawingVisibleOnTimeframe(vis, "1h")).toBe(true);
    expect(isDrawingVisibleOnTimeframe(vis, "1d")).toBe(false);
    expect(isDrawingVisibleOnTimeframe(vis, "1y")).toBe(true);
  });

  it("checks priceBasis eligibility, range timeframe with daily research layer, and instrument title formatting", () => {
    expect(supportsPriceBasis({ marketType: "swap" })).toBe(true);
    expect(supportsPriceBasis({ marketType: "future" })).toBe(true);
    expect(supportsPriceBasis({ marketType: "spot" })).toBe(false);

    expect(formatInstrumentTitle({ displaySymbol: "600519.SH", name: "贵州茅台" })).toBe("贵州茅台 (600519.SH)");
    expect(formatInstrumentTitle({ displaySymbol: "600519.SH", name: "" })).toBe("600519.SH");
    expect(formatInstrumentTitle({ displaySymbol: "600519.SH", name: "\uFFFD\uFFFD" })).toBe("600519.SH");

    const aapl = {
      identityVersion: 2, instrumentId: "vi2_aapl", venueId: "US", symbol: "AAPL", displaySymbol: "AAPL",
      marketType: "spot", assetClass: "equity", calendarId: "XNYS", adjustmentEligible: true,
    } as Instrument;
    const docWithDailyLayer: ChartDocument = {
      id: "c1",
      instrument: aapl,
      series: {
        identityVersion: 1, seriesId: "s-aapl-1d", instrumentId: aapl.instrumentId, capability: "ohlcv",
        timeframe: "1d", priceBasis: "last", sessionScope: "regular", adjustment: "split",
        adjustmentAnchor: null, importId: null,
      },
      chartType: "candles",
      panes: [{ id: "price", height: 3, collapsed: false }],
      indicators: [],
      comparisons: [],
      drawings: {},
      display: {},
      layers: [{
        id: "quant-strat", label: "SMA Cross", instrumentId: aapl.instrumentId, timeframe: "1d",
        adjustment: "split", window: { from: "2025-01-01T00:00:00Z", to: "2026-01-01T00:00:00Z" },
        panes: [], visible: true, version: "v1", symbol: "AAPL", digest: "a".repeat(64),
      }],
    };
    expect(resolveRangeTimeframe(docWithDailyLayer, "2h")).toBe("1d");
    expect(resolveRangeTimeframe({ ...docWithDailyLayer, layers: [] }, "2h")).toBe("2h");
  });

  it("downmixes stereo 48kHz 60s AudioBuffer to 22.05kHz mono WAV under 3 MB", () => {
    const sampleRate = 48_000;
    const length = sampleRate * 60;
    const left = new Float32Array(length).fill(0.5);
    const right = new Float32Array(length).fill(-0.5);
    const fakeBuffer = {
      sampleRate,
      length,
      numberOfChannels: 2,
      getChannelData: (ch: number) => (ch === 0 ? left : right),
    } as unknown as AudioBuffer;
    const wav = encodeAudioBufferToWav(fakeBuffer);
    expect(wav.byteLength).toBeLessThan(3 * 1024 * 1024);
  });

  it("formats alert trigger log entries with timeframe, alert name, optional detail, and legacy alert fallback", () => {
    const existingAlert = {
      id: "al-5m",
      name: "XAUUSD.cn 5分钟做【空】警报",
      target: {
        kind: "series" as const,
        instrument: { displaySymbol: "XAUUSD.cn" } as Instrument,
        series: { timeframe: "5m" } as ChartDocument["series"],
      },
    } as Alert;
    const alerts: Record<string, Alert> = { "al-5m": existingAlert };

    // New fired entry with snapshot alertName + timeframe and distinct default message.
    const snapshotted: Fired = {
      id: "fi-1", alertId: "al-5m", alertName: "XAUUSD.cn 5分钟做【空】警报", timeframe: "5m",
      at: 1000, barTime: 1000, instrumentId: "i1", symbol: "XAUUSD.cn", message: "XAUUSD.cn 已触发", delivered: {},
    };
    expect(formatAlertLogEntry(snapshotted, alerts)).toEqual({
      title: "XAUUSD.cn, 5m",
      primary: "XAUUSD.cn 5分钟做【空】警报",
      detail: "XAUUSD.cn 已触发",
    });

    // When alertName equals message, do not duplicate the text in detail.
    expect(formatAlertLogEntry({ ...snapshotted, message: "XAUUSD.cn 5分钟做【空】警报" }, alerts)).toEqual({
      title: "XAUUSD.cn, 5m",
      primary: "XAUUSD.cn 5分钟做【空】警报",
      detail: null,
    });

    // Explicitly unnamed snapshot (alertName: null) keeps message and does not adopt a later alert rename.
    expect(formatAlertLogEntry({ ...snapshotted, alertName: null }, alerts)).toEqual({
      title: "XAUUSD.cn, 5m",
      primary: "XAUUSD.cn 已触发",
      detail: null,
    });

    // Legacy fired entry without alertName/timeframe backfills from existing alert.
    const legacy: Fired = {
      id: "fi-old", alertId: "al-5m", at: 1000, barTime: 1000,
      instrumentId: "i1", symbol: "XAUUSD.cn", message: "XAUUSD.cn 已触发", delivered: {},
    };
    expect(formatAlertLogEntry(legacy, alerts)).toEqual({
      title: "XAUUSD.cn, 5m",
      primary: "XAUUSD.cn 5分钟做【空】警报",
      detail: "XAUUSD.cn 已触发",
    });

    // Legacy fired entry whose alert was deleted falls back cleanly to symbol + message.
    expect(formatAlertLogEntry({ ...legacy, alertId: "al-deleted" }, alerts)).toEqual({
      title: "XAUUSD.cn",
      primary: "XAUUSD.cn 已触发",
      detail: null,
    });
  });
});
