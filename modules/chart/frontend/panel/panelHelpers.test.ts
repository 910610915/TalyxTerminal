import { describe, expect, it } from "vitest";
import type { Instrument } from "@talyx/vocab";
import { formatInstrumentTitle } from "../chart/Legend";
import { isDrawingVisibleOnTimeframe } from "../chart/timeframes";
import type { Alert, ChartDocument, Fired } from "../wire";
import { alertPrimaryAction, buildAlertContextMenuItems, buildBatchAlertMenuItems, formatAlertLogEntry, formatRestartInactiveNotice, resolveAlertChartId } from "../rail/AlertsPanel";
import { alertHasDrawingOperand, cloneAlertSpec, normalizeAlertTimeframe, parseExpiryInput, replacePrimaryCondition, supportsFootprintAlertTimeframe } from "./AlertDialog";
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

  it("maps alert states to primary actions, builds clone specs safely, and structures alert context & batch menus", () => {
    const now = 1_700_000_000_000;
    expect(alertPrimaryAction({ state: "active", reason: null, expiresAt: null }, now)).toEqual({
      kind: "pause", icon: "pause", label: "Pause",
    });
    expect(alertPrimaryAction({ state: "paused", reason: null, expiresAt: null }, now)).toEqual({
      kind: "resume", icon: "play", label: "Resume",
    });
    expect(alertPrimaryAction({ state: "paused", reason: { code: "source_failed", message: "Offline" }, expiresAt: null }, now)).toEqual({
      kind: "retry", icon: "refresh", label: "Retry",
    });
    expect(alertPrimaryAction({ state: "triggered", reason: null, expiresAt: null }, now)).toEqual({
      kind: "restart", icon: "play", label: "Restart",
    });
    expect(alertPrimaryAction({ state: "expired", reason: null, expiresAt: now - 1000 }, now)).toEqual({
      kind: "edit-expired", icon: "play", label: "Restart",
    });
    // A paused alert whose expiration passed should also route to editing expiration.
    expect(alertPrimaryAction({ state: "paused", reason: null, expiresAt: now - 1000 }, now)).toEqual({
      kind: "edit-expired", icon: "play", label: "Restart",
    });

    const baseAlert: Alert = {
      id: "al-1",
      revision: 3,
      state: "expired",
      reason: null,
      source: null,
      outdated: false,
      createdAt: now - 5000,
      updatedAt: now - 1000,
      lastFiredAt: null,
      fireCount: 0,
      target: {
        kind: "series",
        instrument: { displaySymbol: "BTC/USDT", instrumentId: "btc" } as Instrument,
        series: { timeframe: "1h" } as ChartDocument["series"],
        chartId: "c1",
      },
      conditions: [{ left: { kind: "price", field: "close" }, op: "crossing_up", right: { kind: "value", value: 100 } }],
      frequency: "once",
      expiresAt: now - 500,
      message: "Crossed 100",
      name: "BTC Break",
      channels: { toast: true, sound: true, mobile: true, soundId: "chime", soundDuration: 5, soundVolume: 70 },
    };

    // Past expiration is cleared on clone; future expiration is preserved.
    const clonedExpired = cloneAlertSpec(baseAlert, now);
    expect(clonedExpired.expiresAt).toBeNull();
    expect(clonedExpired.name).toBe("BTC Break");
    expect(clonedExpired.channels).toEqual(baseAlert.channels);
    expect(clonedExpired.channels).not.toBe(baseAlert.channels);

    const clonedFuture = cloneAlertSpec({ ...baseAlert, state: "paused", expiresAt: now + 60_000 }, now);
    expect(clonedFuture.expiresAt).toBe(now + 60_000);
    // An alert already marked expired also clears expiresAt on clone even if clock shifted.
    const clonedExpiredState = cloneAlertSpec({ ...baseAlert, state: "expired", expiresAt: now + 60_000 }, now);
    expect(clonedExpiredState.expiresAt).toBeNull();

    // Resolving chartId for edit/clone handles closed original charts, matching open charts, and empty workspace cleanly.
    const openCharts = {
      cEth: { chart: { document: { instrument: { instrumentId: "eth" } } } },
      cBtc: { chart: { document: { instrument: { instrumentId: "btc" } } } },
    };
    expect(resolveAlertChartId(baseAlert, { c1: { chart: { document: { instrument: { instrumentId: "btc" } } } }, ...openCharts }, "cEth")).toBe("c1");
    expect(resolveAlertChartId(baseAlert, openCharts, "cEth")).toBe("cBtc");
    expect(resolveAlertChartId(baseAlert, { cEth: openCharts.cEth }, "cEth")).toBe("cEth");
    expect(resolveAlertChartId(baseAlert, {}, undefined)).toBe("");
    expect(resolveAlertChartId({ target: { kind: "watchlist", watchlistId: "wl-1", timeframe: "1h" } }, openCharts, "cEth")).toBe("cEth");

    expect(alertHasDrawingOperand(baseAlert)).toBe(false);
    expect(alertHasDrawingOperand({
      conditions: [{ left: { kind: "price", field: "close" }, op: "crossing", right: { kind: "drawing", chartId: "c1", drawingId: "d1" } }],
    })).toBe(true);

    // Batch restart notice formatting.
    expect(formatRestartInactiveNotice({ restarted: 2, skippedExpired: 0, failed: 0 })).toBeNull();
    expect(formatRestartInactiveNotice({ restarted: 1, skippedExpired: 1, failed: 0 })).toContain("1 expired alert");
    expect(formatRestartInactiveNotice({ restarted: 1, skippedExpired: 2, failed: 0 })).toContain("2 expired alerts");
    expect(formatRestartInactiveNotice({ restarted: 1, skippedExpired: 0, failed: 1 })).toContain("1 alert");
    expect(formatRestartInactiveNotice({ restarted: 0, skippedExpired: 0, failed: 3 })).toContain("3 alerts");
    expect(formatRestartInactiveNotice({ restarted: 1, skippedExpired: 2, failed: 1 })).toContain("2 expired");

    // Context menu structure: 4 per-alert actions + separated 3 batch actions with accurate disabled flags.
    const noop = () => undefined;
    const items = buildAlertContextMenuItems(
      { state: "triggered", reason: null, expiresAt: null },
      {
        nowMs: now,
        hasActive: false,
        hasInactive: true,
        busy: false,
        onPrimary: noop,
        onEdit: noop,
        onClone: noop,
        onDelete: noop,
        onRestartInactive: noop,
        onPauseAll: noop,
        onRemoveInactive: noop,
      },
    );
    expect(items.map(item => ({
      id: item.id,
      label: item.label,
      icon: item.icon,
      tone: item.tone,
      separated: Boolean(item.separated),
      disabled: Boolean(item.disabled),
    }))).toEqual([
      { id: "primary", label: "Restart", icon: "play", tone: undefined, separated: false, disabled: false },
      { id: "edit", label: "Edit…", icon: "edit", tone: undefined, separated: false, disabled: false },
      { id: "clone", label: "Clone", icon: "copy", tone: undefined, separated: false, disabled: false },
      { id: "delete", label: "Delete", icon: "trash", tone: "danger", separated: false, disabled: false },
      { id: "restart-all", label: "Restart all inactive", icon: "play", tone: undefined, separated: true, disabled: false },
      { id: "pause-all", label: "Pause all", icon: "pause", tone: undefined, separated: false, disabled: true },
      { id: "remove-inactive", label: "Remove all inactive alerts", icon: "trash", tone: "danger", separated: false, disabled: false },
    ]);

    const headerBusy = buildBatchAlertMenuItems({
      hasActive: true,
      hasInactive: true,
      busy: true,
      onRestartInactive: noop,
      onPauseAll: noop,
      onRemoveInactive: noop,
    });
    expect(headerBusy.every(item => item.disabled)).toBe(true);
    expect(headerBusy[0].separated).toBeFalsy();
  });
});
