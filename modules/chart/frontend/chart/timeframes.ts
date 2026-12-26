/* Timeframes in Market's vocabulary: s, m, h, d, w, M (or mo), y; aligned UTC unless the calendar says otherwise. */
import {
  isSubMinuteTimeframe as vocabIsSubMinuteTimeframe,
  normalizeTimeframe,
  timeframeDivides as vocabTimeframeDivides,
  timeframeMs as vocabTimeframeMs,
} from "@talyx/vocab";

/** Return the canonical Market timeframe string (e.g. "1M" -> "1mo", "4H" -> "4h"), falling back to trimmed input. */
export function canonicalTimeframe(timeframe: string): string {
  try {
    return normalizeTimeframe(timeframe);
  } catch {
    return timeframe.trim();
  }
}

/** True when two timeframe strings refer to the same canonical timeframe (e.g. "1M" and "1mo"). */
export function sameTimeframe(a: string | null | undefined, b: string | null | undefined): boolean {
  if (!a || !b) return false;
  return canonicalTimeframe(a) === canonicalTimeframe(b);
}

/** Canonicalize and deduplicate a list of timeframes while preserving first-seen order. */
export function normalizeTimeframeList(list: readonly string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of list) {
    if (typeof item !== "string" || !item.trim()) continue;
    const canonical = canonicalTimeframe(item);
    if (!seen.has(canonical)) {
      seen.add(canonical);
      out.push(canonical);
    }
  }
  return out;
}

export type CustomTimeframeUnit = "s" | "m" | "h" | "d" | "w" | "mo";

const CUSTOM_UNIT_MAX: Record<CustomTimeframeUnit, number> = {
  s: 59,
  m: 1439,
  h: 23,
  d: 365,
  w: 52,
  mo: 120,
};

/** Validate a user-entered custom timeframe number + unit, returning its canonical Market timeframe or an error key. */
export function validateCustomTimeframe(
  rawCount: string | number,
  unit: CustomTimeframeUnit,
): { ok: true; timeframe: string } | { ok: false; max: number; unit: CustomTimeframeUnit; reason: "invalid" | "range" } {
  const text = typeof rawCount === "number" ? String(rawCount) : rawCount.trim();
  if (!/^\d+$/.test(text)) {
    return { ok: false, max: CUSTOM_UNIT_MAX[unit], unit, reason: "invalid" };
  }
  const count = Number(text);
  const max = CUSTOM_UNIT_MAX[unit];
  if (!Number.isSafeInteger(count) || count < 1 || count > max) {
    return { ok: false, max, unit, reason: "range" };
  }
  try {
    return { ok: true, timeframe: normalizeTimeframe(`${count}${unit}`) };
  } catch {
    return { ok: false, max, unit, reason: "invalid" };
  }
}

export function parseTimeframe(timeframe: string): { count: number; unit: string } {
  let normalized: string;
  try {
    normalized = normalizeTimeframe(timeframe);
  } catch {
    throw new Error(`Not a timeframe: ${timeframe}`);
  }
  const match = /^(\d+)(mo|[smhdwy])$/.exec(normalized);
  if (!match) throw new Error(`Not a timeframe: ${timeframe}`);
  return { count: Number(match[1]), unit: match[2] };
}

/** Nominal length (months as 30 days); for spacing future bars of 24/7 markets and sizing calendar requests. */
export function timeframeMs(timeframe: string): number {
  let ms: number | null;
  try {
    ms = vocabTimeframeMs(timeframe, true);
  } catch {
    throw new Error(`Not a timeframe: ${timeframe}`);
  }
  if (ms === null) throw new Error(`Not a timeframe: ${timeframe}`);
  return ms;
}

/** True when `timeframe` is strictly shorter than 1 minute (e.g. 1s..30s). */
export function isSubMinuteTimeframe(timeframe: string): boolean {
  try {
    return vocabIsSubMinuteTimeframe(timeframe);
  } catch {
    return false;
  }
}

/** True when `target` bars are exact whole-number groups of `base` bars. */
export function timeframeDivides(base: string, target: string, continuous = false): boolean {
  return vocabTimeframeDivides(base, target, continuous);
}

export function isDailyOrLonger(timeframe: string): boolean {
  return ["d", "w", "mo", "y"].includes(parseTimeframe(timeframe).unit);
}

/** TradingView's way of writing it: 1m, 15m, 1h, 4h, 1D, 1W, 1M. */
export function timeframeLabel(timeframe: string): string {
  const { count, unit } = parseTimeframe(timeframe);
  return `${count}${{ s: "s", m: "m", h: "h", d: "D", w: "W", mo: "M", y: "Y" }[unit]}`;
}

export type VisibilityUnit = "seconds" | "minutes" | "hours" | "days" | "weeks" | "months";
export interface VisibilityBand { enabled: boolean; from: number; to: number }

const VISIBILITY_UNIT: Record<string, { unit: VisibilityUnit; scale: number }> = {
  s: { unit: "seconds", scale: 1 }, // i18n-ignore: TimeUnit enum key
  m: { unit: "minutes", scale: 1 }, // i18n-ignore: TimeUnit enum key
  h: { unit: "hours", scale: 1 }, // i18n-ignore: TimeUnit enum key
  d: { unit: "days", scale: 1 }, // i18n-ignore: TimeUnit enum key
  w: { unit: "weeks", scale: 1 }, // i18n-ignore: TimeUnit enum key
  M: { unit: "months", scale: 1 }, // i18n-ignore: TimeUnit enum key
  mo: { unit: "months", scale: 1 }, // i18n-ignore: TimeUnit enum key
  y: { unit: "months", scale: 12 }, // i18n-ignore: TimeUnit enum key
};

/** Whether a drawing's per-timeframe visibility bands permit showing it on `timeframe`. */
export function isDrawingVisibleOnTimeframe(
  visibility: Partial<Record<VisibilityUnit, VisibilityBand>> | undefined,
  timeframe: string | null | undefined,
): boolean {
  if (!visibility || !timeframe) return true;
  let parsed: { count: number; unit: string };
  try {
    parsed = parseTimeframe(timeframe);
  } catch {
    return true;
  }
  const mapped = VISIBILITY_UNIT[parsed.unit];
  if (!mapped) return true;
  const band = visibility[mapped.unit];
  if (!band) return true;
  const value = parsed.count * mapped.scale;
  return band.enabled && value >= band.from && value <= band.to;
}
