import { t } from "../i18n";
import { kindLabel } from "./data";

export type ImportKind = "" | "bars" | "quotes" | "trades";
export type ImportPreset =
  | ""
  | "mt5_bars"
  | "mt5_ticks"
  | "generic_ohlcv"
  | "generic_quotes"
  | "generic_trades";
export type ImportDelimiter = "" | "comma" | "tab" | "whitespace" | "semicolon";
export type ColumnOverrides = Record<string, string>;

export interface ScannedFile {
  file: string;
  kind?: string | null;
  timeframe?: string | null;
  market?: string;
  code?: string;
  rows?: number;
  estimated?: boolean;
  rejected?: number;
  instrumentId?: string | null;
  problem?: string;
  delimiter?: string | null;
  hasHeader?: boolean;
  preset?: string | null;
  columns?: string[];
  sampleRows?: string[][];
  detectedMapping?: Record<string, string>;
  fileBytes?: number;
}

export interface ImportResult {
  rows: number;
  instruments: number;
  matched?: number;
  unmatched?: string[];
  unmatchedCount?: number;
  rejectedCount: number;
  rejectedRows: { line: number; reason: string }[];
}

export interface SelectOption<V extends string = string> {
  value: V;
  label: () => string;
}

export const MARKET_OPTIONS: SelectOption[] = [
  { value: "", label: () => t("Auto-detect") },
  { value: "US", label: () => t("US") },
  { value: "CN", label: () => t("A-shares") },
  { value: "HK", label: () => t("HK") },
  { value: "TW", label: () => t("Taiwan") },
  { value: "FX", label: () => t("FX and metals") },
  { value: "binance", label: () => "Binance" },
  { value: "okx", label: () => "OKX" },
  { value: "bybit", label: () => "Bybit" },
];

export const KIND_OPTIONS: SelectOption<ImportKind>[] = [
  { value: "", label: () => t("Auto-detect") },
  { value: "bars", label: () => t("Bars") },
  { value: "quotes", label: () => t("Quote ticks") },
  { value: "trades", label: () => t("Trade ticks") },
];

export const TIMEFRAME_OPTIONS: SelectOption[] = [
  { value: "", label: () => t("Auto-detect") },
  { value: "1s", label: () => t("1 second") },
  { value: "5s", label: () => t("5 seconds") },
  { value: "10s", label: () => t("10 seconds") },
  { value: "15s", label: () => t("15 seconds") },
  { value: "30s", label: () => t("30 seconds") },
  { value: "1m", label: () => t("1 minute") },
  { value: "5m", label: () => t("5 minutes") },
  { value: "15m", label: () => t("15 minutes") },
  { value: "30m", label: () => t("30 minutes") },
  { value: "1h", label: () => t("1 hour") },
  { value: "4h", label: () => t("4 hours") },
  { value: "1d", label: () => t("Daily") },
  { value: "1w", label: () => t("Weekly") },
];

export const PRESET_OPTIONS: SelectOption<ImportPreset>[] = [
  { value: "", label: () => t("Auto-detect") },
  { value: "mt5_bars", label: () => t("MT5 Bars") },
  { value: "mt5_ticks", label: () => t("MT5 Ticks") },
  { value: "generic_ohlcv", label: () => t("Generic OHLCV") },
  { value: "generic_quotes", label: () => t("Generic Quotes") },
  { value: "generic_trades", label: () => t("Generic Trades") },
];

export const DELIMITER_OPTIONS: SelectOption<ImportDelimiter>[] = [
  { value: "", label: () => t("Auto-detect") },
  { value: "comma", label: () => t("Comma (,)") },
  { value: "tab", label: () => t("Tab") },
  { value: "whitespace", label: () => t("Space") },
  { value: "semicolon", label: () => t("Semicolon (;)") },
];

export const TIMEZONE_OPTIONS: SelectOption[] = [
  { value: "", label: () => t("Auto-detect") },
  { value: "UTC", label: () => "UTC" },
  { value: "America/New_York", label: () => "America/New_York" },
  { value: "Asia/Shanghai", label: () => "Asia/Shanghai" },
  { value: "Asia/Hong_Kong", label: () => "Asia/Hong_Kong" },
  { value: "Asia/Taipei", label: () => "Asia/Taipei" },
  { value: "Europe/London", label: () => "Europe/London" },
];

export interface BuildSpecInput {
  kind: ImportKind;
  timeframe: string;
  preset: ImportPreset;
  delimiter: ImportDelimiter;
  market: string;
  timezone: string;
  columns: ColumnOverrides;
}

export function buildImportSpec(input: BuildSpecInput): Record<string, unknown> {
  const spec: Record<string, unknown> = {};
  if (input.kind) spec.kind = input.kind;
  if (input.timeframe && input.kind !== "quotes" && input.kind !== "trades") {
    spec.timeframe = input.timeframe;
  }
  if (input.preset) spec.preset = input.preset;
  if (input.delimiter) spec.delimiter = input.delimiter;
  if (input.market) spec.market = input.market;
  if (input.timezone) spec.timezone = input.timezone;
  const cleanedColumns: Record<string, string> = {};
  for (const [field, value] of Object.entries(input.columns)) {
    const trimmed = value.trim();
    if (trimmed !== "") cleanedColumns[field] = trimmed;
  }
  if (Object.keys(cleanedColumns).length > 0) {
    spec.columns = cleanedColumns;
  }
  return spec;
}

export function importKindLabel(kind: string | null | undefined, timeframe: string | null | undefined): string {
  if (kind === "quotes") return t("Quote ticks");
  if (kind === "trades") return t("Trade ticks");
  return kindLabel("ohlcv", timeframe ?? null);
}

export function formatDelimiterLabel(delimiter: string | null | undefined): string {
  switch (delimiter) {
    case "comma":
      return t("Comma");
    case "tab":
      return t("Tab");
    case "whitespace":
      return t("Space");
    case "semicolon":
      return t("Semicolon");
    default:
      return "";
  }
}

export function formatPresetLabel(preset: string | null | undefined): string {
  switch (preset) {
    case "mt5_bars":
      return t("MT5 Bars");
    case "mt5_ticks":
      return t("MT5 Ticks");
    case "generic_ohlcv":
      return t("Generic OHLCV");
    case "generic_quotes":
      return t("Generic Quotes");
    case "generic_trades":
      return t("Generic Trades");
    default:
      return "";
  }
}

export function fileFormatMeta(file: ScannedFile): string {
  const parts: string[] = [];
  const delim = formatDelimiterLabel(file.delimiter);
  if (delim) parts.push(delim);
  const preset = formatPresetLabel(file.preset);
  if (preset) parts.push(preset);
  if (file.hasHeader === false) parts.push(t("No header"));
  return parts.join(" · ");
}

export function formatEstimatedRows(rows: number | undefined, estimated: boolean | undefined): string {
  if (rows === undefined) return "";
  const formatted = rows.toLocaleString("en-US");
  return estimated ? `≈ ${formatted}` : formatted;
}

export function needsMappingReview(files: ScannedFile[] | null): boolean {
  if (!files || !files.length) return false;
  return files.some(
    file =>
      (file.hasHeader === false || Boolean(file.problem)) &&
      Array.isArray(file.sampleRows) &&
      file.sampleRows.length > 0,
  );
}

export function pickInspectableFile(files: ScannedFile[] | null): ScannedFile | null {
  if (!files || !files.length) return null;
  return (
    files.find(file => Boolean(file.problem) && (file.sampleRows?.length ?? 0) > 0) ??
    files.find(file => file.hasHeader === false && (file.sampleRows?.length ?? 0) > 0) ??
    files.find(file => (file.sampleRows?.length ?? 0) > 0) ??
    null
  );
}

export interface MappingFieldDef {
  key: string;
  label: () => string;
}

export function mappingFieldsForKind(kind: string | null | undefined): MappingFieldDef[] {
  const base: MappingFieldDef[] = [
    { key: "time", label: () => t("Date / Time") },
    { key: "date", label: () => t("Date (split)") },
    { key: "timeOfDay", label: () => t("Time (split)") },
  ];
  if (kind === "quotes") {
    return [
      ...base,
      { key: "bid", label: () => t("Bid") },
      { key: "ask", label: () => t("Ask") },
      { key: "flags", label: () => t("Flags (optional)") },
      { key: "code", label: () => t("Symbol (optional)") },
    ];
  }
  if (kind === "trades") {
    return [
      ...base,
      { key: "price", label: () => t("Price") },
      { key: "size", label: () => t("Size") },
      { key: "side", label: () => t("Side (optional)") },
      { key: "code", label: () => t("Symbol (optional)") },
    ];
  }
  return [
    ...base,
    { key: "open", label: () => t("Open") },
    { key: "high", label: () => t("High") },
    { key: "low", label: () => t("Low") },
    { key: "close", label: () => t("Close") },
    { key: "volume", label: () => t("Volume (optional)") },
    { key: "code", label: () => t("Symbol (optional)") },
  ];
}

export function columnOptionLabel(column: string, index: number, hasHeader: boolean | undefined): string {
  if (hasHeader === false) return t("Col {index}", { index });
  return `${index}: ${column}`;
}

export function isUnsupportedPickerError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const code = "code" in error ? String((error as { code: unknown }).code) : "";
  if (code === "unsupported") return true;
  const message = "message" in error ? String((error as { message: unknown }).message).toLowerCase() : "";
  return message.includes("unsupported") || message.includes("desktop");
}
