/* Number formats of the board. Numbers keep one format in both languages; large amounts use K / M / B / T in English
   and 万 / 亿 / 万亿 in Chinese, as A-share users read them. */
import { language } from "@talyx/sdk";

export const num = (v: number | null | undefined, dp: number) =>
  v == null || Number.isNaN(v) ? "–" : v.toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
/** Choose decimal precision dynamically so sub-$1 prices keep 4-6 significant digits (never truncating to 0.00). */
export function priceDp(v: number | null | undefined, fallbackDp = 2): number {
  if (v == null || !Number.isFinite(v) || v === 0) return fallbackDp;
  const a = Math.abs(v);
  if (a >= 1) return fallbackDp;
  if (a >= 0.1) return Math.max(fallbackDp, 4);
  if (a >= 0.01) return Math.max(fallbackDp, 5);
  const leadingZeros = Math.max(0, Math.floor(-Math.log10(a)));
  return Math.min(8, Math.max(fallbackDp, leadingZeros + 3));
}
export const fmtPrice = (v: number | null | undefined, fallbackDp = 2) =>
  v == null || !Number.isFinite(v) ? "–" : num(v, priceDp(v, fallbackDp));
const sign = (v: number) => v > 0 ? "+" : v < 0 ? "−" : "";
export const pct = (v: number | null | undefined, dp = 2) => v == null ? "–" : sign(v) + Math.abs(v).toFixed(dp) + "%";
export const signed = (v: number | null | undefined, dp = 2) => v == null ? "–" : sign(v) + num(Math.abs(v), dp);
/** The class for a figure's direction (the user's up and down colours). */
export const dir = (v: number | null | undefined) => v == null || v === 0 ? "" : v > 0 ? "mkb-up" : "mkb-down";

export function compact(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "–";
  const a = Math.abs(v);
  const f = (x: number, unit: string) => {
    const ax = Math.abs(x);
    return (ax >= 100 ? x.toFixed(0) : ax >= 10 ? x.toFixed(1) : x.toFixed(2)) + unit;
  };
  if (language() === "zh-CN") return a >= 1e12 ? f(v / 1e12, " 万亿") : a >= 1e8 ? f(v / 1e8, " 亿") : a >= 1e4 ? f(v / 1e4, " 万") : String(Math.round(v));
  return a >= 1e12 ? f(v / 1e12, "T") : a >= 1e9 ? f(v / 1e9, "B") : a >= 1e6 ? f(v / 1e6, "M") : a >= 1e3 ? f(v / 1e3, "K") : String(Math.round(v));
}

/** Compact CNY monetary amount (e.g. Dragon-Tiger seats & net buy): in zh-CN non-zero values < 1万 always include "元". */
export function compactCny(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return "–";
  const a = Math.abs(v);
  if (a === 0) return "0";
  if (language() === "zh-CN" && a < 1e4) return `${num(Math.round(v), 0)} 元`;
  return compact(v);
}
