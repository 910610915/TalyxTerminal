/* Number and date formatting shared across all Quant pages.
   Signed quantities carry + / true minus (−); unsigned shares carry no sign; a value that rounds to zero has no sign. */
import { intlLocale } from "@talyx/sdk";
import { t } from "../i18n";

const two = (value: number) => String(value).padStart(2, "0");
const asDate = (value: Date | number): Date => (value instanceof Date ? value : new Date(value));
const formats = new Map<number, Intl.NumberFormat>();

/** A plain number; a negative one takes the true minus (−), and one that rounds to zero has no sign. */
export const nf = (value: number | null | undefined, digits = 2): string => {
  if (value == null || Number.isNaN(value) || !Number.isFinite(value)) return "";
  let format = formats.get(digits);
  if (!format) {
    format = new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
    formats.set(digits, format);
  }
  const text = format.format(value);
  return /^-0(\.0+)?$/.test(text) ? text.slice(1) : text.replace(/^-/, "\u2212");
};

/** Signed quantities (returns, P&L, IC, deltas): + or true minus (−). */
export const sgn = (value: number | null | undefined, digits = 2): string => {
  if (value == null || Number.isNaN(value) || !Number.isFinite(value)) return "";
  const mag = nf(Math.abs(value), digits);
  if (/^0(\.0+)?$/.test(mag)) return mag;
  return (value > 0 ? "+" : value < 0 ? "\u2212" : "") + mag;
};

/** A signed percentage from a fraction (0.05 -> "+5.0%"). */
export const pc = (value: number | null | undefined, digits = 1): string =>
  value == null || Number.isNaN(value) || !Number.isFinite(value) ? "" : sgn(value * 100, digits) + "%";

/** An unsigned share from a fraction (turnover, weights, win rate). */
export const pct = (value: number | null | undefined, digits = 1): string =>
  value == null || Number.isNaN(value) || !Number.isFinite(value) ? "" : nf(value * 100, digits) + "%";

/** A change in percentage points from fractions. */
export const pp = (value: number, digits = 1): string =>
  t("{value} pt", { value: sgn(value * 100, digits) });

/** True when a formatted numeric/percent string displays zero ("0", "0.0", "0.0%", "0.00"). */
export const isZeroText = (text: string): boolean => /^0(\.0+)?%?$/.test(text.trim());

/** Direction token for TxKeyNumber (`"up" | "down" | undefined`). */
export const tone = (value: number | null | undefined): "up" | "down" | undefined =>
  value == null || Number.isNaN(value) ? undefined : value > 0 ? "up" : value < 0 ? "down" : undefined;

/** Direction token suppressed to neutral when the formatted text rounds to zero. */
export const toneFor = (value: number | null | undefined, text: string): "up" | "down" | undefined =>
  isZeroText(text) ? undefined : tone(value);

/** CSS class name for directional up/down coloring (`"tx-up" | "tx-down" | undefined`). */
export const toneClass = (value: number | null | undefined): "tx-up" | "tx-down" | undefined =>
  value == null || Number.isNaN(value) ? undefined : value > 0 ? "tx-up" : value < 0 ? "tx-down" : undefined;

/** CSS class name suppressed to neutral when the formatted text rounds to zero. */
export const toneClassFor = (value: number | null | undefined, text: string): "tx-up" | "tx-down" | undefined =>
  isZeroText(text) ? undefined : toneClass(value);

/** A UTC day: "Oct 30, 2026". */
export const mdy = (value: Date | number): string =>
  asDate(value).toLocaleDateString(intlLocale(), { timeZone: "UTC", month: "short", day: "numeric", year: "numeric" });

/** "Oct 30". */
export const md = (value: Date | number): string =>
  asDate(value).toLocaleDateString(intlLocale(), { timeZone: "UTC", month: "short", day: "numeric" });

/** "13:24". */
export const hm = (value: Date | number): string => {
  const d = asDate(value);
  return `${two(d.getUTCHours())}:${two(d.getUTCMinutes())}`;
};

/** "Jan 2016". */
export const my = (value: Date | number): string =>
  asDate(value).toLocaleDateString(intlLocale(), { timeZone: "UTC", month: "short", year: "numeric" });

/** "13:24 UTC". */
export const clock = (value: Date | number): string => `${hm(value)} UTC`;

/** "Oct 30, 13:24 UTC". */
export const when = (value: Date | number): string => `${md(value)}, ${clock(value)}`;

/** "1:48" for an elapsed time in seconds (never negative). */
export const elapsed = (seconds: number): string => {
  const at = Math.max(0, seconds);
  return `${Math.floor(at / 60)}:${two(Math.floor(at % 60))}`;
};

/** A data setting's ISO date ("2016-01-04") as "Jan 4, 2016". */
export const dayText = (iso: string | undefined | null): string =>
  iso ? mdy(Date.parse(iso.slice(0, 10) + "T00:00:00Z")) : "";

/** A data setting's ISO date ("2016-01-04") as "Jan 2016". */
export const monthText = (iso: string | undefined | null): string =>
  iso ? my(Date.parse(iso.slice(0, 10) + "T00:00:00Z")) : "";

/** Compact duration in seconds ("4.2 s", "38 s", or "2:15"). */
export const secondsText = (value: number | null | undefined): string =>
  value == null ? "" : value < 10 ? `${value.toFixed(1)} s` : value < 100 ? `${Math.round(value)} s` : elapsed(value);
