import { describe, expect, it } from "vitest";
import {
  buildImportSpec,
  columnOptionLabel,
  DELIMITER_OPTIONS,
  fileFormatMeta,
  formatEstimatedRows,
  importKindLabel,
  isUnsupportedPickerError,
  KIND_OPTIONS,
  mappingFieldsForKind,
  needsMappingReview,
  pickInspectableFile,
  PRESET_OPTIONS,
  TIMEFRAME_OPTIONS,
  type ScannedFile,
} from "./importUtils";

describe("ImportDialog spec building & options", () => {
  it("exposes sub-minute timeframes, all real-world delimiters, presets, and tick kinds", () => {
    const tfValues = TIMEFRAME_OPTIONS.map(o => o.value);
    expect(tfValues).toContain("1s");
    expect(tfValues).toContain("5s");
    expect(tfValues).toContain("10s");
    expect(tfValues).toContain("15s");
    expect(tfValues).toContain("30s");
    expect(tfValues).toContain("1m");
    expect(tfValues).toContain("1d");

    expect(KIND_OPTIONS.map(o => o.value)).toEqual(["", "bars", "quotes", "trades"]);
    expect(DELIMITER_OPTIONS.map(o => o.value)).toEqual(["", "comma", "tab", "whitespace", "semicolon"]);
    expect(PRESET_OPTIONS.map(o => o.value)).toEqual([
      "",
      "mt5_bars",
      "mt5_ticks",
      "generic_ohlcv",
      "generic_quotes",
      "generic_trades",
    ]);
  });

  it("omits timeframe for quotes/trades and trims blank column overrides", () => {
    expect(
      buildImportSpec({
        kind: "bars",
        timeframe: "5s",
        preset: "mt5_bars",
        delimiter: "tab",
        market: "FX",
        timezone: "UTC",
        columns: { date: "0", timeOfDay: "1", open: "2", close: "   " },
      }),
    ).toEqual({
      kind: "bars",
      timeframe: "5s",
      preset: "mt5_bars",
      delimiter: "tab",
      market: "FX",
      timezone: "UTC",
      columns: { date: "0", timeOfDay: "1", open: "2" },
    });

    expect(
      buildImportSpec({
        kind: "quotes",
        timeframe: "1m",
        preset: "mt5_ticks",
        delimiter: "",
        market: "FX",
        timezone: "",
        columns: {},
      }),
    ).toEqual({
      kind: "quotes",
      preset: "mt5_ticks",
      market: "FX",
    });

    expect(
      buildImportSpec({
        kind: "trades",
        timeframe: "1s",
        preset: "",
        delimiter: "whitespace",
        market: "",
        timezone: "",
        columns: { time: "0", price: "1", size: "2", side: "3" },
      }),
    ).toEqual({
      kind: "trades",
      delimiter: "whitespace",
      columns: { time: "0", price: "1", size: "2", side: "3" },
    });
  });

  it("formats data kind, delimiter/preset metadata, and estimated row counts cleanly", () => {
    expect(importKindLabel("quotes", null)).toBe("Quote ticks");
    expect(importKindLabel("trades", null)).toBe("Trade ticks");
    expect(importKindLabel("bars", "1s")).toBe("1 second");
    expect(importKindLabel("bars", "5s")).toBe("5 seconds");
    expect(importKindLabel("bars", "1d")).toBe("Daily");

    expect(
      fileFormatMeta({
        file: "EURUSD_M1.tsv",
        delimiter: "tab",
        preset: "mt5_bars",
        hasHeader: true,
      }),
    ).toBe("Tab · MT5 Bars");

    expect(
      fileFormatMeta({
        file: "EURUSD.txt",
        delimiter: "whitespace",
        preset: "generic_ohlcv",
        hasHeader: false,
      }),
    ).toBe("Space · Generic OHLCV · No header");

    expect(formatEstimatedRows(1800000, true)).toBe("≈ 1,800,000");
    expect(formatEstimatedRows(252, false)).toBe("252");
    expect(formatEstimatedRows(undefined, false)).toBe("");
  });
});

describe("ImportDialog preview inspection & picker error handling", () => {
  it("triggers column mapping review automatically for headerless or problem files with samples", () => {
    const cleanFile: ScannedFile = {
      file: "AAPL_1d.csv",
      kind: "bars",
      timeframe: "1d",
      hasHeader: true,
      columns: ["date", "open", "high", "low", "close"],
      sampleRows: [["2024-01-02", "100", "102", "99", "101"]],
    };
    const headerlessFile: ScannedFile = {
      file: "EURUSD_1m.txt",
      kind: "bars",
      hasHeader: false,
      columns: ["0", "1", "2", "3", "4", "5"],
      sampleRows: [["2024.01.02", "00:01:00", "1.10", "1.11", "1.09", "1.105"]],
    };
    const problemFile: ScannedFile = {
      file: "CUSTOM.csv",
      problem: "Needs a time or date column and open, high, low and close",
      hasHeader: true,
      columns: ["a", "b", "c"],
      sampleRows: [["2024-01-02", "10", "11"]],
    };

    expect(needsMappingReview([cleanFile])).toBe(false);
    expect(needsMappingReview([cleanFile, headerlessFile])).toBe(true);
    expect(needsMappingReview([cleanFile, problemFile])).toBe(true);

    // Problem file takes priority for inspection over clean or headerless files
    expect(pickInspectableFile([cleanFile, headerlessFile, problemFile])?.file).toBe("CUSTOM.csv");
    expect(pickInspectableFile([cleanFile, headerlessFile])?.file).toBe("EURUSD_1m.txt");
    expect(pickInspectableFile([cleanFile])?.file).toBe("AAPL_1d.csv");
  });

  it("returns appropriate column mapping fields per data kind and formats header vs headerless labels", () => {
    expect(mappingFieldsForKind("bars").map(f => f.key)).toEqual([
      "time",
      "date",
      "timeOfDay",
      "open",
      "high",
      "low",
      "close",
      "volume",
      "code",
    ]);
    expect(mappingFieldsForKind("quotes").map(f => f.key)).toEqual([
      "time",
      "date",
      "timeOfDay",
      "bid",
      "ask",
      "flags",
      "code",
    ]);
    expect(mappingFieldsForKind("trades").map(f => f.key)).toEqual([
      "time",
      "date",
      "timeOfDay",
      "price",
      "size",
      "side",
      "code",
    ]);

    expect(columnOptionLabel("0", 0, false)).toBe("Col 0");
    expect(columnOptionLabel("<DATE>", 0, true)).toBe("0: <DATE>");
  });

  it("identifies unsupported desktop picker errors in browser dev mode", () => {
    expect(isUnsupportedPickerError({ code: "unsupported", message: "No desktop bridge" })).toBe(true);
    expect(isUnsupportedPickerError(new Error("File picker unsupported in browser"))).toBe(true);
    expect(isUnsupportedPickerError(new Error("Permission denied"))).toBe(false);
    expect(isUnsupportedPickerError(null)).toBe(false);
  });
});
